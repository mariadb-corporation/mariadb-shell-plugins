// Copyright (c) 2026, MariaDB plc.
//
// This program is free software; you can redistribute it and/or modify
// it under the terms of the GNU General Public License, version 2.0,
// as published by the Free Software Foundation.
//
// This program is distributed in the hope that it will be useful, but
// WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
// the GNU General Public License, version 2.0, for more details.
//
// You should have received a copy of the GNU General Public License
// along with this program; if not, write to the Free Software Foundation, Inc.,
// 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

// The upstream side of dba_plugin's differential test of the operator port
// (dba_core/tests/unit/test_cluster_differential.py): reads one test vector
// per line on stdin, {"fn": <name>, "args": {...}}, runs the mariadb-operator
// function it names and writes one line per vector to stdout: {"ok": <result>},
// {"err": <message>} or {"panic": <message>}.
//
// A GTID is [domain, server, sequence]; a Galera reading is
// {"kind": "state"|"bootstrap", "version", "uuid", "seqno", "safe_to_bootstrap"}.
// Build it with build.py.

package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"sort"

	"github.com/go-logr/logr"
	mariadbv1alpha1 "github.com/mariadb-operator/mariadb-operator/v26/api/v1alpha1"
	galeractrl "github.com/mariadb-operator/mariadb-operator/v26/pkg/controller/galera"
	replctrl "github.com/mariadb-operator/mariadb-operator/v26/pkg/controller/replication"
	"github.com/mariadb-operator/mariadb-operator/v26/pkg/environment"
	galeraconfig "github.com/mariadb-operator/mariadb-operator/v26/pkg/galera/config"
	"github.com/mariadb-operator/mariadb-operator/v26/pkg/galera/recovery"
	"github.com/mariadb-operator/mariadb-operator/v26/pkg/replication"
	"github.com/mariadb-operator/mariadb-operator/v26/pkg/statefulset"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
)

var discard = logr.Discard()

type gtidJSON []uint64

func (g gtidJSON) gtid() *replication.Gtid {
	if g == nil {
		return nil
	}
	return &replication.Gtid{DomainID: uint32(g[0]), ServerID: uint32(g[1]), SequenceID: g[2]}
}

func toJSON(g *replication.Gtid) gtidJSON {
	if g == nil {
		return nil
	}
	return gtidJSON{uint64(g.DomainID), uint64(g.ServerID), g.SequenceID}
}

func toJSONList(gtids []replication.Gtid) []gtidJSON {
	answer := []gtidJSON{}
	for i := range gtids {
		answer = append(answer, toJSON(&gtids[i]))
	}
	return answer
}

func fromJSONList(gtids []gtidJSON) []replication.Gtid {
	answer := []replication.Gtid{}
	for _, g := range gtids {
		answer = append(answer, *g.gtid())
	}
	return answer
}

type reading struct {
	Kind            string `json:"kind"`
	Version         string `json:"version"`
	UUID            string `json:"uuid"`
	Seqno           int    `json:"seqno"`
	SafeToBootstrap bool   `json:"safe_to_bootstrap"`
}

func (r *reading) recoverer() recovery.GaleraRecoverer {
	if r == nil {
		return nil
	}
	if r.Kind == "state" {
		return &recovery.GaleraState{Version: r.Version, UUID: r.UUID, Seqno: r.Seqno, SafeToBootstrap: r.SafeToBootstrap}
	}
	return &recovery.Bootstrap{UUID: r.UUID, Seqno: r.Seqno}
}

// outcome is a value or an error, for functions answering several.
func outcome(value any, err error) map[string]any {
	if err != nil {
		return map[string]any{"err": err.Error()}
	}
	return map[string]any{"ok": value}
}

type handler func(args json.RawMessage) (any, error)

func decode[T any](args json.RawMessage) T {
	var value T
	if err := json.Unmarshal(args, &value); err != nil {
		panic(fmt.Sprintf("bad arguments: %v", err))
	}
	return value
}

var handlers = map[string]handler{
	// pkg/replication/gtid.go
	"gtid_parse": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Raw string }](args)
		g, err := replication.ParseGtid(a.Raw)
		return toJSON(g), err
	},
	"gtid_parse_for_domain": func(args json.RawMessage) (any, error) {
		a := decode[struct {
			Raw    string
			Domain uint32
		}](args)
		g, err := replication.ParseGtidWithDomainId(a.Raw, a.Domain, discard)
		return toJSON(g), err
	},
	"gtid_compare": func(args json.RawMessage) (any, error) {
		a := decode[struct{ A, B gtidJSON }](args)
		g, o := a.A.gtid(), a.B.gtid()
		less, lessErr := g.LessThan(o)
		greater, greaterErr := g.GreaterThan(o)
		diff, diffErr := g.Diff(o)
		return map[string]any{"less": outcome(less, lessErr), "greater": outcome(greater, greaterErr),
			"diff": outcome(diff, diffErr)}, nil
	},
	"gtid_raw_in_meta_file": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Data string }](args)
		return replication.ParseRawGtidInMetaFile([]byte(a.Data))
	},
	"gtid_parse_all": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Raw string }](args)
		gtids, err := replication.ParseAllGtids(a.Raw)
		return toJSONList(gtids), err
	},
	"gtid_filter_by_domain": func(args json.RawMessage) (any, error) {
		a := decode[struct {
			Gtids   []gtidJSON
			Domains []uint32
		}](args)
		return toJSONList(replication.FilterByDomain(fromJSONList(a.Gtids), a.Domains...)), nil
	},
	"gtid_to_position": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Gtids []gtidJSON }](args)
		return replication.GtidsToString(fromJSONList(a.Gtids)...), nil
	},
	"gtid_merge_by_domain": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Lists [][]gtidJSON }](args)
		lists := make([][]replication.Gtid, len(a.Lists))
		for i, l := range a.Lists {
			lists[i] = fromJSONList(l)
		}
		return toJSONList(replication.MergeByDomain(lists...)), nil
	},

	// pkg/galera/recovery/recovery.go
	"grastate_unmarshal": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Text string }](args)
		var s recovery.GaleraState
		if err := s.Unmarshal([]byte(a.Text)); err != nil {
			return nil, err
		}
		return reading{Kind: "state", Version: s.Version, UUID: s.UUID, Seqno: s.Seqno, SafeToBootstrap: s.SafeToBootstrap}, nil
	},
	"grastate_marshal": func(args json.RawMessage) (any, error) {
		r := decode[reading](args)
		s := recovery.GaleraState{Version: r.Version, UUID: r.UUID, Seqno: r.Seqno, SafeToBootstrap: r.SafeToBootstrap}
		text, err := s.Marshal()
		return string(text), err
	},
	"bootstrap_validate": func(args json.RawMessage) (any, error) {
		r := decode[reading](args)
		b := recovery.Bootstrap{UUID: r.UUID, Seqno: r.Seqno}
		return nil, b.Validate()
	},
	"bootstrap_unmarshal": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Text string }](args)
		var b recovery.Bootstrap
		if err := b.Unmarshal([]byte(a.Text), discard); err != nil {
			return nil, err
		}
		return reading{Kind: "bootstrap", UUID: b.UUID, Seqno: b.Seqno}, nil
	},
	"recoverer_compare": func(args json.RawMessage) (any, error) {
		a := decode[struct{ A, B *reading }](args)
		return a.A.recoverer().Compare(a.B.recoverer()), nil
	},

	// pkg/galera/config
	"kv_marshal": func(args json.RawMessage) (any, error) {
		a := decode[struct {
			Key, Value string
			Quoted     bool
		}](args)
		return galeraconfig.DiffKvMarshal(a.Key, a.Value, a.Quoted), nil
	},
	"kv_unmarshal": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Text string }](args)
		key, value, quoted, err := galeraconfig.DiffKvUnmarshal(a.Text)
		return []any{key, value, quoted}, err
	},
	"provider_options_marshal": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Options map[string]string }](args)
		return galeraconfig.DiffProviderMarshal(a.Options), nil
	},
	"provider_options_unmarshal": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Text string }](args)
		return galeraconfig.DiffProviderUnmarshal(a.Text)
	},
	"wrap_ip": func(args json.RawMessage) (any, error) {
		return galeraconfig.DiffWrapIPAddress(decode[struct{ IP string }](args).IP)
	},
	"this_host_ip": func(args json.RawMessage) (any, error) {
		return galeraconfig.DiffThisHostIP(decode[struct{ IP string }](args).IP)
	},
	"sst_receive_address": func(args json.RawMessage) (any, error) {
		return galeraconfig.DiffSSTReceiveAddress(decode[struct{ IP string }](args).IP)
	},
	"gmcast_listen_address": func(args json.RawMessage) (any, error) {
		return galeraconfig.DiffGmcastListenAddress(decode[struct{ IP string }](args).IP)
	},
	"ist_receive_address": func(args json.RawMessage) (any, error) {
		return galeraconfig.DiffISTReceiveAddress(decode[struct{ IP string }](args).IP)
	},
	"updated_config_line": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Line, IP string }](args)
		return galeraconfig.DiffUpdatedConfigLine(a.Line, a.IP)
	},
	"update_config": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Config, IP string }](args)
		text, err := galeraconfig.UpdateConfig([]byte(a.Config), &environment.PodEnvironment{PodIP: a.IP})
		return string(text), err
	},
	"galera_config_file": galeraConfigFile,

	// pkg/controller/replication/config.go, pkg/statefulset
	"pod_index": func(args json.RawMessage) (any, error) {
		i, err := statefulset.PodIndex(decode[struct{ Name string }](args).Name)
		if err != nil {
			return nil, err
		}
		return *i, nil
	},
	"server_id": func(args json.RawMessage) (any, error) {
		a := decode[struct {
			Pod   string
			Start int
		}](args)
		return replctrl.DiffServerID(a.Pod, a.Start)
	},
	"replication_config": func(args json.RawMessage) (any, error) {
		a := decode[struct{ Env environment.PodEnvironment }](args)
		text, err := replctrl.NewReplicationConfig(&a.Env)
		return string(text), err
	},

	// pkg/controller/replication/relay_log.go, failover.go
	"has_relay_log_events": func(args json.RawMessage) (any, error) {
		a := decode[struct {
			IOPos      *string `json:"io_pos"`
			CurrentPos *string `json:"current_pos"`
			Domain     uint32
		}](args)
		return replctrl.HasRelayLogEvents(&mariadbv1alpha1.ReplicaStatusVars{GtidIOPos: a.IOPos, GtidCurrentPos: a.CurrentPos},
			a.Domain, discard)
	},
	"furthest_advanced": func(args json.RawMessage) (any, error) {
		a := decode[struct {
			Candidates []struct {
				Name string
				Gtid gtidJSON
			}
		}](args)
		candidates := make([]replctrl.DiffCandidate, len(a.Candidates))
		for i, c := range a.Candidates {
			candidates[i] = replctrl.DiffCandidate{Name: c.Name, Gtid: c.Gtid.gtid()}
		}
		return replctrl.DiffFurthestAdvanced(candidates), nil
	},
	"promotion_candidate": promotionCandidate,

	// pkg/controller/galera/recovery_status.go
	"recovery": func(args json.RawMessage) (any, error) {
		a := decode[struct {
			Name      string
			Replicas  int32
			State     map[string]*reading
			Recovered map[string]*reading
			Force     *string
		}](args)
		state := map[string]*recovery.GaleraState{}
		for pod, r := range a.State {
			state[pod] = r.recoverer().(*recovery.GaleraState)
		}
		recovered := map[string]*recovery.Bootstrap{}
		for pod, r := range a.Recovered {
			recovered[pod] = r.recoverer().(*recovery.Bootstrap)
		}
		complete, src, err := galeractrl.DiffRecovery(a.Name, a.Replicas, state, recovered, a.Force)
		answer := map[string]any{"complete": complete}
		if err != nil {
			answer["source"] = map[string]any{"err": err.Error()}
		} else {
			source := map[string]any{"pod": src.Pod}
			if src.Bootstrap != nil {
				source["uuid"], source["seqno"] = src.Bootstrap.UUID, src.Bootstrap.Seqno
			}
			answer["source"] = map[string]any{"ok": source}
		}
		return answer, nil
	},
	"valid_seqno": func(args json.RawMessage) (any, error) {
		return galeractrl.DiffValidSeqno(decode[struct{ Reading *reading }](args).Reading.recoverer()), nil
	},
	"should_skip": func(args json.RawMessage) (any, error) {
		return galeractrl.DiffShouldSkip(decode[struct{ Reading *reading }](args).Reading.recoverer()), nil
	},
}

// galeraConfigFile renders ConfigFile.Marshal for a Galera MariaDB `name`
// in `namespace` and its Pod `pod_index`; it answers the file and the
// members' addresses it wrote, for the port to be given the same.
func galeraConfigFile(args json.RawMessage) (any, error) {
	a := decode[struct {
		Name, Namespace string
		Replicas        int32
		PodIndex        int    `json:"pod_index"`
		PodIP           string `json:"pod_ip"`
		LibPath         string `json:"lib_path"`
		Threads         int
		SST             string
		RootPassword    string            `json:"root_password"`
		ProviderOptions map[string]string `json:"provider_options"`
		TLS             bool
		TLSRequired     bool   `json:"tls_required"`
		TLSSST          bool   `json:"tls_sst"`
		CA              string `json:"ca"`
		ServerCert      string `json:"server_cert"`
		ServerKey       string `json:"server_key"`
		ClientCert      string `json:"client_cert"`
		ClientKey       string `json:"client_key"`
	}](args)
	mdb := &mariadbv1alpha1.MariaDB{ObjectMeta: metav1.ObjectMeta{Name: a.Name, Namespace: a.Namespace}}
	mdb.Spec.Replicas = a.Replicas
	mdb.Spec.Galera = &mariadbv1alpha1.Galera{Enabled: true, GaleraSpec: mariadbv1alpha1.GaleraSpec{
		SST: mariadbv1alpha1.SST(a.SST), GaleraLibPath: a.LibPath, ReplicaThreads: a.Threads,
		ProviderOptions: a.ProviderOptions,
	}}
	if a.TLS {
		mdb.Spec.TLS = &mariadbv1alpha1.TLS{Enabled: true, Required: ptr.To(a.TLSRequired), GaleraSSTEnabled: ptr.To(a.TLSSST)}
	}
	env := &environment.PodEnvironment{
		PodName: statefulset.PodName(mdb.ObjectMeta, a.PodIndex), PodIP: a.PodIP, MariadbRootPassword: a.RootPassword,
		TLSCACertPath: a.CA, TLSServerCertPath: a.ServerCert, TLSServerKeyPath: a.ServerKey,
		TLSClientCertPath: a.ClientCert, TLSClientKeyPath: a.ClientKey,
	}
	text, err := galeraconfig.NewConfigFile(mdb, discard).Marshal(env)
	if err != nil {
		return nil, err
	}
	members := make([]string, a.Replicas)
	for i := range members {
		members[i] = statefulset.PodFQDNWithService(mdb.ObjectMeta, i, mdb.InternalServiceKey().Name)
	}
	return map[string]any{"file": string(text), "members": members, "node_name": env.PodName}, nil
}

// promotionCandidate is FurthestAdvancedReplica on what was read from the
// replicas: findCandidates' checks in its order, on upstream's functions,
// then the sort and furthestAdvancedCandidate. Its SQL reads are the inputs.
func promotionCandidate(args json.RawMessage) (any, error) {
	a := decode[struct {
		Replicas []struct {
			Name       string
			Ready      *bool
			IORunning  *bool `json:"io_running"`
			SQLRunning *bool `json:"sql_running"`
			Domain     *uint32
			IOPos      *string `json:"io_pos"`
			CurrentPos *string `json:"current_pos"`
		}
	}](args)
	candidates := []replctrl.DiffCandidate{}
	for _, r := range a.Replicas {
		if !ptr.Deref(r.Ready, false) || !ptr.Deref(r.IORunning, false) || !ptr.Deref(r.SQLRunning, false) ||
			r.Domain == nil {
			continue
		}
		status := &mariadbv1alpha1.ReplicaStatusVars{GtidIOPos: r.IOPos, GtidCurrentPos: r.CurrentPos}
		hasEvents, err := replctrl.HasRelayLogEvents(status, *r.Domain, discard)
		if err != nil || hasEvents || r.CurrentPos == nil {
			continue
		}
		current, err := replication.ParseGtidWithDomainId(*r.CurrentPos, *r.Domain, discard)
		if err != nil {
			continue
		}
		candidates = append(candidates, replctrl.DiffCandidate{Name: r.Name, Gtid: current})
	}
	sort.Slice(candidates, func(i, j int) bool { return candidates[i].Name < candidates[j].Name })
	if len(candidates) == 0 {
		return nil, fmt.Errorf("no promotion candidates were found")
	}
	name := replctrl.DiffFurthestAdvanced(candidates)
	if name == nil {
		return nil, fmt.Errorf("no furthest advanced candidate was found")
	}
	return *name, nil
}

func run(line []byte) (answer map[string]any) {
	defer func() {
		if r := recover(); r != nil {
			answer = map[string]any{"panic": fmt.Sprint(r)}
		}
	}()
	var vector struct {
		Fn   string
		Args json.RawMessage
	}
	if err := json.Unmarshal(line, &vector); err != nil {
		panic(fmt.Sprintf("bad vector: %v", err))
	}
	h, ok := handlers[vector.Fn]
	if !ok {
		panic(fmt.Sprintf("unknown function %q", vector.Fn))
	}
	return outcome(h(vector.Args))
}

func main() {
	in := bufio.NewScanner(os.Stdin)
	in.Buffer(make([]byte, 1<<20), 1<<26)
	out := bufio.NewWriter(os.Stdout)
	defer out.Flush()
	encoder := json.NewEncoder(out)
	encoder.SetEscapeHTML(false)
	for in.Scan() {
		if err := encoder.Encode(run(in.Bytes())); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(2)
		}
	}
	if err := in.Err(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
}
