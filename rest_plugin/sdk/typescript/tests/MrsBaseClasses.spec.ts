/*
 * Copyright (c) 2023, 2025, Oracle and/or its affiliates.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License, version 2.0,
 * as published by the Free Software Foundation.
 *
 * This program is designed to work with certain software (including
 * but not limited to OpenSSL) that is licensed under separate terms, as
 * designated in a particular file or component or in included license
 * documentation.  The authors of MySQL hereby grant you an additional
 * permission to link the program and your derivative works with the
 * separately licensed software that they have either included with
 * the program or referenced in the documentation.
 *
 * This program is distributed in the hope that it will be useful,  but
 * WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
 * the GNU General Public License, version 2.0, for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with this program; if not, write to the Free Software Foundation, Inc.,
 * 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
    IFindManyOptions, IFindUniqueOptions, JsonValue, MrsBaseObjectQuery, MrsBaseSchema, MrsBaseService,
    MrsDownstreamDocumentData, MrsBaseObjectCreate, IFindFirstOptions, MrsDownstreamDocumentListData,
    MrsBaseObjectDelete, MrsBaseObjectUpdate, IMrsDeleteResult, IMrsFunctionResponse, MrsBaseObjectFunctionCall,
    IMrsProcedureResponse, MrsBaseObjectProcedureCall, JsonObject, MrsAuthenticate, MrsBaseObject,
    BigInteger, MrsAuthenticationMechanism,
} from "../MrsBaseClasses";

// fixtures
interface ITableMetadata1 {
    id?: number,
    str?: string,
    num?: number,
    bool?: boolean,
    json?: JsonValue,
    oneToMany?: ITableMetadata2[];
}

interface ITableMetadata2 {
    id?: number,
    str?: string,
    oneToOne?: ITableMetadata3;
}

interface ITableMetadata3 {
    id?: number,
    str?: string;
}

const service: MrsBaseService = new MrsBaseService("/foo");
const schema: MrsBaseSchema = new MrsBaseSchema(service, "/bar");

interface IFetchMockCall {
    matchBody?: string;
    matchUrl?: string;
    response: string;
    statusCode: number;
}

class FetchMock {
    private static singleton?: FetchMock;
    #calls: IFetchMockCall[] = [];

    private constructor() {
        // class is used as a singleton
    }

    public static push({
        matchBody,
        matchUrl,
        response = "{}",
        statusCode = 200,
    }: {
        matchBody?: string,
        matchUrl?: string,
        response?: string,
        statusCode?: number,
    } = {
        response: "{}",
        statusCode: 200,
    }) {
        if (FetchMock.singleton !== undefined) {
            FetchMock.singleton.#calls.push({ matchBody, matchUrl, response, statusCode });

            return this;
        }

        FetchMock.singleton = new FetchMock();
        FetchMock.singleton.#calls.push({ matchBody, matchUrl, response, statusCode });

        vi.stubGlobal("fetch", vi.fn((url: string, { body }: { body: string }) => {
            const call = FetchMock.singleton!.#calls.pop() ?? { response: "{}", statusCode: 200 };
            const { matchBody, matchUrl } = call;
            if ((matchUrl !== undefined && matchUrl !== url) || (matchBody !== undefined && matchBody !== body)) {
                // in the end, this just means it is a Bad Request
                return Promise.resolve(new Response(null, { status: 400 }));
            }

            const { response, statusCode } = call;
            const type = "application/json";

            return Promise.resolve(new Response(new Blob([response], { type }), { status: statusCode }));
        }));

        return this;
    }

    public static clear () {
        if (FetchMock.singleton !== undefined && FetchMock.singleton.#calls.length > 0) {
            FetchMock.singleton.#calls = [];
        }
    }
}

describe("numbers in a response", () => {
    const create = async (body: string, options: { bigIntKeys?: string[], fixedPointKeys?: string[]; }) => {
        vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(body)));
        const service = new MrsBaseService("https://localhost:8443/foo");
        const request = new MrsBaseObjectCreate<object, object, [], string[], string[]>(
            new MrsBaseSchema(service, "/bar"), "/baz", { data: {} }, options);
        const document = await request.fetch();

        return { ...document } as Record<string, unknown>;
    };

    afterEach(() => {
        vi.unstubAllGlobals();
    });

    it("can be fixed-point ones with and without a fraction", async () => {
        const got = await create(
            `{"_metadata":{},"a":10.00,"b":0.00,"c":100,"d":-1.50,"e":0.12345678901234567890,"f":null}`,
            { fixedPointKeys: ["a", "b", "c", "d", "e", "f"] });

        expect(got).toEqual({ a: 10, b: 0, c: 100, d: -1.5, e: "0.1234567890123456789", f: null });
    });

    it("are converted in nested rows, and strings with the same key are not", async () => {
        const got = await create(
            `{"_metadata":{},"id":1,"rows":[{"id":9007199254740993,"price":"cheap"}],` +
            `"other":{"id":"abc","price":1.10}}`,
            { bigIntKeys: ["id"], fixedPointKeys: ["price"] });

        expect(got).toEqual({
            id: 1, rows: [{ id: 9007199254740993n, price: "cheap" }], other: { id: "abc", price: 1.1 },
        });
    });
});

describe("MRS SDK API", () => {
    beforeEach(() => {
        vi.restoreAllMocks();
        FetchMock.clear();
        // the tests share one session: none starts with the GTID of another one's write
        service.session.gtid = undefined;
    });

    describe("when authenticating a user", () => {
        const username = "user";
        const password = "pwd";
        const authApp = "foobar";
        const vendorId = "0x31000000000000000000000000000000";

        beforeEach(() => {
            FetchMock
                .push({ matchUrl: "/foo/authentication/login" })
                .push({
                    matchUrl: "/foo/authentication/authApps",
                    response: JSON.stringify([{ name: authApp, vendorId }]),
                });
        });

        describe("and providing a vendor id", () => {
            it("no further vendor id lookup happens", async () => {
                const query = new MrsAuthenticate(service, authApp, username, password, vendorId);

                await query.submit();
                expect(fetch).toHaveBeenCalledOnce();
                expect(fetch).toHaveBeenNthCalledWith(1, "/foo/authentication/login", expect.anything());
            });
        });

        describe("and not providing a vendor id", () => {
            it("vendor id lookup finishes successfully", async () => {
                const query = new MrsAuthenticate(service, authApp, username, password);

                await query.submit();
                expect(fetch).toHaveBeenCalledTimes(2);
                expect(fetch).toHaveBeenNthCalledWith(1, "/foo/authentication/authApps", expect.anything());
                expect(fetch).toHaveBeenLastCalledWith("/foo/authentication/login", expect.anything());
            });

            it("command throws an authentication error", async () => {
                const query = new MrsAuthenticate(service, "<nonexisting>", username, password);

                await expect(async () => {
                    await query.submit();
                }).rejects
                    .toThrowError("Authentication failed. The authentication app does not exist.");
            });
        });

        describe("and asking for the password mechanism", () => {
            afterEach(() => {
                delete service.session.accessToken; // reset session
            });

            it.each([
                ["an app given only by name", undefined],
                ["an MRS app", "0x30000000000000000000000000000000"],
            ])("sends the password in one step without a vendor id lookup for %s", async (_, vendor) => {
                FetchMock.clear();
                FetchMock.push({
                    matchUrl: "/foo/authentication/login",
                    matchBody: JSON.stringify({ username, password, authApp, sessionType: "bearer" }),
                    response: JSON.stringify({ accessToken: "abc" }),
                });
                const query = new MrsAuthenticate(service, authApp, username, password, vendor, "password");

                const result = await query.submit();
                expect(fetch).toHaveBeenCalledOnce();
                expect(result).toEqual({ authApp, jwt: "abc" });
            });

            it.each([
                ["no access token", {}],
                ["a null access token", { accessToken: null }],
                ["an empty access token", { accessToken: "" }],
            ])("reports a server that returns %s", async (_, answer) => {
                FetchMock.clear();
                FetchMock.push({ matchUrl: "/foo/authentication/login", response: JSON.stringify(answer) });
                const query = new MrsAuthenticate(service, authApp, username, password, undefined, "password");

                const result = await query.submit();
                expect(result.errorCode).toBe(401);
                expect(result.errorMessage).toMatch(/answered without an access token/);
                expect(service.session.accessToken).toBeUndefined();
            });

            it("names the app it signed in to, as SCRAM does", async () => {
                service.session.authApp = "the app before";
                FetchMock.clear();
                FetchMock.push({
                    matchUrl: "/foo/authentication/login",
                    response: JSON.stringify({ accessToken: "abc" }),
                });
                const query = new MrsAuthenticate(service, authApp, username, password, undefined, "password");

                await query.submit();
                expect(service.session.authApp).toBe(authApp);
                delete service.session.authApp;
            });
        });

        describe("and asking for SCRAM", () => {
            it("fails for an app that isn't an MRS app", async () => {
                const query = new MrsAuthenticate(service, authApp, username, password, vendorId, "scram");

                await expect(async () => {
                    await query.submit();
                }).rejects
                    .toThrowError("Authentication failed. Only MRS authentication apps support SCRAM.");
                expect(fetch).not.toHaveBeenCalled();
            });
        });

        describe("and asking for an unknown mechanism", () => {
            it("fails before any request", async () => {
                const query = new MrsAuthenticate(service, authApp, username, password, vendorId,
                    "Password" as MrsAuthenticationMechanism);

                await expect(async () => {
                    await query.submit();
                }).rejects
                    .toThrowError('Authentication failed. Unknown authentication mechanism "Password".');
                expect(fetch).not.toHaveBeenCalled();
            });

            it("takes null for none, as a JavaScript caller may pass it", async () => {
                const query = new MrsAuthenticate(service, authApp, username, password, vendorId,
                    null as unknown as MrsAuthenticationMechanism);

                await query.submit();
                expect(fetch).toHaveBeenCalledOnce();
                expect(fetch).toHaveBeenNthCalledWith(1, "/foo/authentication/login", expect.anything());
            });
        });

        describe("and the sign-in failing", () => {
            const earlierToken = "token-of-the-user-before";
            const mrsVendorId = "0x30000000000000000000000000000000";

            beforeEach(() => {
                service.session.accessToken = earlierToken;
            });

            afterEach(() => {
                delete service.session.accessToken;
            });

            it("forgets the earlier user's token when SCRAM fails on the way", async () => {
                vi.spyOn(service.session, "sendClientFirst").mockRejectedValue(new Error("The network is down."));
                const query = new MrsAuthenticate(service, authApp, username, password, mrsVendorId);

                await expect(async () => {
                    await query.submit();
                }).rejects.toThrowError("The network is down.");
                expect(service.session.accessToken).toBeUndefined();
            });

            it("reports a SCRAM answer without an access token and forgets the earlier one", async () => {
                FetchMock.clear();
                // the answers are taken last pushed first: the challenge, then the final answer without a token
                FetchMock
                    .push({ matchUrl: "/foo/authentication/login", response: "{}" })
                    .push({
                        matchUrl: "/foo/authentication/login",
                        response: JSON.stringify({ nonce: "abc", salt: [1, 2, 3], iterations: 1 }),
                    });
                const query = new MrsAuthenticate(service, authApp, username, password, mrsVendorId);

                const result = await query.submit();
                expect(result.jwt).toBeUndefined();
                expect(result.errorCode).toBe(401);
                expect(result.errorMessage).toMatch(/answered without an access token/);
                expect(service.session.accessToken).toBeUndefined();
                // signed out: no app either, though SCRAM's first step had named the new one
                expect(service.session.authApp).toBeUndefined();
            });

            it("keeps the session for SCRAM without a password, before any request", async () => {
                const query = new MrsAuthenticate(service, authApp, username, "", mrsVendorId);

                const result = await query.submit();
                expect(result.errorCode).toBe(1);
                expect(result.errorMessage).toBe("No password given.");
                expect(fetch).not.toHaveBeenCalled();
                expect(service.session.accessToken).toBe(earlierToken);
            });

            it("keeps the session where the app does not exist", async () => {
                const query = new MrsAuthenticate(service, "<nonexisting>", username, password);

                await expect(async () => {
                    await query.submit();
                }).rejects
                    .toThrowError("Authentication failed. The authentication app does not exist.");
                expect(service.session.accessToken).toBe(earlierToken);
            });
        });
    });

    describe("when deauthenticating a user", () => {
        const accessToken = "ABC";

        beforeEach(() => {
            FetchMock.push();
        });

        it("fails if there is no user that is currently authenticated", async () => {
            await expect(async () => {
                await service.deauthenticate();
            }).rejects
                .toThrowError("No user is currently authenticated.");
        });

        it("includes the appropriate access token in the request", async () => {
            service.session.accessToken = accessToken;

            await service.deauthenticate();

            expect(fetch).toHaveBeenCalledTimes(1);
            expect(fetch).toHaveBeenCalledWith("/foo/authentication/logout", expect.objectContaining({
                method: "POST",
                headers: {
                    "Authorization": `Bearer ${accessToken}`,
                },
            }));
        });

        it("resets the existing session state", async () => {
            service.session.accessToken = accessToken;
            service.session.authApp = "foobar";

            await service.deauthenticate();

            expect(service.session.accessToken).toBeUndefined();
            expect(service.session.authApp).toBeUndefined();
        });
    });

    describe("when retrieving REST documents", () => {
        beforeEach(() => {
            const response = `{
                "count": 2,
                "hasMore": false,
                "limit": 25,
                "offset": 0,
                "items": [{
                    "big": 123,
                    "dec": 1.23456789012345678,
                    "id": 1,
                    "str": "qux",
                    "_metadata": {
                        "etag": "XYZ"
                    },
                    "links": [{
                        "href": "http://localhost:8443/foo/bar/baz/1",
                        "rel": "self"
                    }]
                }, {
                    "big": 18446744073709551615,
                    "dec": 1.234,
                    "id": 2,
                    "str": "quux",
                    "_metadata": {
                        "etag": "ZYX"
                    },
                    "links": [{
                        "href": "http://localhost:8443/foo/bar/baz/2",
                        "rel": "self"
                    }]
                }],
                "links": [{
                    "rel": "self",
                    "href": "foo/bar/baz/"
                }, {
                    "rel": "next",
                    "href": "foo/bar/baz/?offset=25"
                }]
            }`;

            FetchMock
                .push({ response })
                .push({ response });
        });

        it("selects fields to include in the result set using the field names", async () => {
            const options: IFindManyOptions<ITableMetadata1, unknown> = {
                select: ["str", "json", "oneToMany.oneToOne.str"],
            };

            const query = new MrsBaseObjectQuery<ITableMetadata1, unknown>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ f: "str,json,oneToMany.oneToOne.str" });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                expect.anything());
        });

        it("selects fields to include in the result set using a field mapper", async () => {
            const options: IFindManyOptions<ITableMetadata1, unknown> = {
                select: {
                    str: true,
                    json: true,
                    oneToMany: {
                        oneToOne: {
                            str: true,
                        },
                    },
                },
            };

            const query = new MrsBaseObjectQuery<ITableMetadata1, unknown>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ f: "str,json,oneToMany.oneToOne.str" });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                expect.anything());
        });

        it("selects fields to exclude from the result set using a field mapper", async () => {
            const options: IFindManyOptions<ITableMetadata1, unknown> = {
                select: {
                    id: false,
                    json: false,
                    oneToMany: {
                        id: false,
                        oneToOne: {
                            id: false,
                        },
                    },
                },
            };

            const query = new MrsBaseObjectQuery<ITableMetadata1, unknown>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ f: "!id,!json,!oneToMany.id,!oneToMany.oneToOne.id" });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                expect.anything());
        });

        it("sets the order of the records in the result set based on a given field using a literal order keyword",
            async () => {
                const options: IFindFirstOptions<ITableMetadata1, unknown, ["num"]> = { orderBy: { num: "DESC" } };
                const query = new MrsBaseObjectQuery<ITableMetadata1, unknown>(schema, "/baz", options);
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"$orderby":{"num":"DESC"}}' });
                expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

        it("sets the order of the records in the result set based on a given field using a numeric order identifier",
            async () => {
                const options: IFindFirstOptions<ITableMetadata1, unknown, ["num"]> = { orderBy: { num: -1 } };
                const query = new MrsBaseObjectQuery<ITableMetadata1, unknown>(schema, "/baz", options);
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"$orderby":{"num":-1}}' });
                expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

        it("filters items where a field is implicitly equal to a given value", async () => {
            const options: IFindUniqueOptions<unknown, ITableMetadata1> = { where: { id: 1 } };
            const query = new MrsBaseObjectQuery<unknown, ITableMetadata1>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"id":1}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("filters items where a field explicitly matches a given value", async () => {
            const options: IFindManyOptions<unknown, ITableMetadata1> = {
                where: {
                    str: {
                        $like: "%foo%",
                    },
                },
            };

            const query = new MrsBaseObjectQuery<unknown, ITableMetadata1>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"str":{"$like":"%foo%"}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("converts bigint values to strings in a query filter", async () => {
            interface ITestDocument { big: BigInteger }
            const options: IFindManyOptions<unknown, ITestDocument> = {
                where: {
                    big: 123n
                }
            };
            const query = new MrsBaseObjectQuery<unknown, { big: BigInteger }>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"big":"123"}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("limits the number of items to include in the result set", async () => {
            const options: IFindManyOptions<unknown, ITableMetadata1> = { take: 2 };
            const query = new MrsBaseObjectQuery<unknown, ITableMetadata1>(schema, "/baz", options);
            await query.fetch();

            expect(fetch).toHaveBeenCalledWith("/foo/bar/baz?limit=2", expect.anything());
        });

        it("limits the number of items to include in the result set where a field matches a given value", async () => {
            const options: IFindManyOptions<unknown, ITableMetadata1> = {
                take: 2,
                where: {
                    id: {
                        $gt: 10,
                    },
                },
            };

            const query = new MrsBaseObjectQuery<unknown, ITableMetadata1>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"id":{"$gt":10}}', limit: "2" });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("skips a number of items to not include in the result set", async () => {
            const options: IFindManyOptions<unknown, unknown> = { skip: 2 };
            const query = new MrsBaseObjectQuery<unknown, unknown>(schema, "/baz", options);
            await query.fetch();

            expect(fetch).toHaveBeenCalledWith("/foo/bar/baz?offset=2", expect.anything());
        });

        it("skips a number of items to not include in the result set where a field matches a given value", async () => {
            const options: IFindManyOptions<unknown, ITableMetadata1> = {
                skip: 2,
                where: {
                    bool: true,
                },
            };

            const query = new MrsBaseObjectQuery<unknown, ITableMetadata1>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"bool":true}', offset: "2" });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("filters items where a field is NULL", async () => {
            const options: IFindManyOptions<unknown, { maybe: number | null }> = {
                where: {
                    maybe: null,
                },
            };

            const query = new MrsBaseObjectQuery<unknown, unknown>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"maybe":{"$null":null}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("filters items where a field is not NULL", async () => {
            const options: IFindManyOptions<unknown, { maybe: number | null }> = {
                where: {
                    maybe: {
                        not: null,
                    },
                },
            };

            const query = new MrsBaseObjectQuery<unknown, unknown>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"maybe":{"$notnull":null}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it(`filters items where a field called "not" is NULL`, async () => {
            const options: IFindManyOptions<unknown, { not: number | null }> = {
                where: {
                    not: null,
                },
            };

            const query = new MrsBaseObjectQuery<unknown, unknown>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"not":{"$null":null}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it(`filters items where a field called "not" is not NULL`, async () => {
            const options: IFindManyOptions<unknown, { not: number | null }> = {
                where: {
                    not: {
                        not: null,
                    },
                },
            };

            const query = new MrsBaseObjectQuery<unknown, unknown>(schema, "/baz", options);
            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"not":{"$notnull":null}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("converts values in the JSON response body to appropriate client-side types", async () => {
            const query = new MrsBaseObjectQuery<unknown, unknown, [], unknown, [], ["big"], ["dec"]>(
                schema, "/baz", undefined, { bigIntKeys: ["big"], fixedPointKeys: ["dec"] });
            await query.fetch();
            const got = await query.fetch();

            expect(got.items[0]).toHaveProperty("big", 123);
            expect(got.items[0]).toHaveProperty("dec", "1.23456789012345678");
            expect(got.items[1]).toHaveProperty("big", 18446744073709551615n);
            expect(got.items[1]).toHaveProperty("dec", 1.234);
        });

        it("metadata are not part of the JSON representation of an application resource instance", async () => {
            const query = new MrsBaseObjectQuery<unknown, unknown>(schema, "/baz");
            const collection = await query.fetch();
            let json = JSON.stringify(collection);
            let got: unknown = JSON.parse(json);

            expect(got).not.toHaveProperty("links");
            expect(got).not.toHaveProperty("count");
            expect(got).not.toHaveProperty("hasMore");
            expect(got).not.toHaveProperty("limit");
            expect(got).not.toHaveProperty("offset");

            const resource = await query.fetchOne();
            json = JSON.stringify(resource);
            got = JSON.parse(json);

            expect(got).not.toHaveProperty("_metadata");
            expect(got).not.toHaveProperty("links");
        });

        it("metadata are not enumerable in an application resource instance", async () => {
            const query = new MrsBaseObjectQuery<unknown, unknown>(schema, "/baz");
            const collection = await query.fetch();

            expect(Object.keys(collection)).toEqual([]);

            const resource = await query.fetchOne() ?? {};
            const keys = Object.keys(resource);

            expect(keys).not.toContain("_metadata");
            expect(keys).not.toContain("links");
        });

        it("metadata are not iterable in an application resource instance", async () => {
            const query = new MrsBaseObjectQuery<unknown, unknown>(schema, "/baz");
            const collection = await query.fetch();

            expect("count" in collection).toBeFalsy();
            expect("hasMore" in collection).toBeFalsy();
            expect("items" in collection).toBeFalsy();
            expect("limit" in collection).toBeFalsy();
            expect("links" in collection).toBeFalsy();
            expect("offset" in collection).toBeFalsy();

            const resource = await query.fetchOne() as MrsDownstreamDocumentData<ITableMetadata1>;

            expect("_metadata" in resource).toBeFalsy();
            expect("links" in resource).toBeFalsy();
        });

        it("metadata are not writable in an application resource instance", async () => {
            const query = new MrsBaseObjectQuery<unknown, unknown>(schema, "/baz");
            const collection = await query.fetch();

            expect(() => {
                collection.count = 0;
            }).toThrowError('The "count" property cannot be changed.');
            expect(() => {
                collection.hasMore = true;
            }).toThrowError('The "hasMore" property cannot be changed.');
            expect(() => {
                collection.limit = 0;
            }).toThrowError('The "limit" property cannot be changed.');
            expect(() => {
                collection.offset = 1;
            }).toThrowError('The "offset" property cannot be changed.');
            expect(() => {
                collection.links = [];
            }).toThrowError('The "links" property cannot be changed.');

            const resource = await query.fetchOne() as MrsDownstreamDocumentData<ITableMetadata1>;

            expect(() => {
                resource._metadata = { etag: "AAA" };
            })
                .toThrowError('The "_metadata" property cannot be changed');
            expect(() => {
                resource.links = [];
            }).toThrowError('The "links" property cannot be changed');
        });

        it("metadata are not removable from an application resource instance", async () => {
            const query = new MrsBaseObjectQuery<unknown, unknown>(schema, "/baz");
            const collection = await query.fetch() as Omit<MrsDownstreamDocumentListData<ITableMetadata1>,
                "count" | "hasMore" | "limit" | "offset" | "links">;

            expect(() => {
                delete collection.count;
            }).toThrowError('The "count" property cannot be deleted.');
            expect(() => {
                delete collection.hasMore;
            }).toThrowError('The "hasMore" property cannot be deleted.');
            expect(() => {
                delete collection.limit;
            }).toThrowError('The "limit" property cannot be deleted.');
            expect(() => {
                delete collection.offset;
            }).toThrowError('The "offset" property cannot be deleted.');
            expect(() => {
                delete collection.links;
            }).toThrowError('The "links" property cannot be deleted.');

            const resource = await query.fetchOne() as Omit<MrsDownstreamDocumentData<ITableMetadata1>,
                "_metadata" | "links">;

            expect(() => {
                delete resource._metadata;
            }).toThrowError('The "_metadata" property cannot be deleted');
            expect(() => {
                delete resource.links;
            }).toThrowError('The "links" property cannot be deleted');
        });

        it("metadata and database object fields are directly accessible in an application resource instance",
            async () => {
                const query = new MrsBaseObjectQuery<unknown, unknown>(schema, "/baz");
                const collection = await query.fetch();

                expect(collection.items).toHaveLength(2);
                expect(collection.items[0].id).toEqual(1);
                expect(collection.items[0].str).toEqual("qux");
                expect(collection.items[1].id).toEqual(2);
                expect(collection.items[1].str).toEqual("quux");
                expect(collection.count).toBeDefined();
                expect(collection.hasMore).toBeDefined();
                expect(collection.limit).toBeDefined();
                expect(collection.links).toBeDefined();

                const resource = await query.fetchOne() as MrsDownstreamDocumentData<ITableMetadata1>;

                expect(resource.id).toEqual(1);
                expect(resource.str).toEqual("qux");
                expect(resource._metadata).toBeDefined();
                expect(resource.links).toBeDefined();
            });

        it("creates a query filter that includes the cursor in the absence of one", async () => {
            type Filterable = Pick<ITableMetadata1, "str">;
            type Iterable = Pick<ITableMetadata1, "id">;
            const query = new MrsBaseObjectQuery<ITableMetadata1, Filterable, [], Iterable>(
                schema, "/baz", { cursor: { id: 10 } });

            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"id":{"$gt":10},"$orderby":{"id":"ASC"}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("includes the cursor in a query filter that does not include it", async () => {
            type Filterable = Pick<ITableMetadata1, "str">;
            type Iterable = Pick<ITableMetadata1, "id">;
            const query = new MrsBaseObjectQuery<ITableMetadata1, Filterable, [], Iterable>(
                schema, "/baz", { where: { str: "foo" }, cursor: { id: 10 } });

            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"str":"foo","id":{"$gt":10},"$orderby":{"id":"ASC"}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("overrides the cursor in a query filter that includes it", async () => {
            type Filterable = Pick<ITableMetadata1, "id" | "str">;
            type Iterable = Pick<ITableMetadata1, "id">;

            // implicit query filter
            let query = new MrsBaseObjectQuery<ITableMetadata1, Filterable, [], Iterable>(
                schema, "/baz", { where: { id: 5 }, cursor: { id: 10 } });

            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"id":{"$gt":10},"$orderby":{"id":"ASC"}}' });
            expect(fetch).toHaveBeenNthCalledWith(1, `/foo/bar/baz?${searchParams.toString()}`,
                expect.anything());

            // explicit query filter
            query = new MrsBaseObjectQuery<ITableMetadata1, Filterable, [], Iterable>(
                schema, "/baz", { where: { id: { $gt: 5 } }, cursor: { id: 10 } });

            await query.fetch();

            searchParams.set("q", '{"id":{"$gt":10},"$orderby":{"id":"ASC"}}');
            expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("ignores any offset in the presence of a cursor", async () => {
            type Iterable = Pick<ITableMetadata1, "id">;
            const query = new MrsBaseObjectQuery<ITableMetadata1, unknown, [], Iterable>(
                schema, "/baz", { skip: 20, cursor: { id: 10 } });

            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"id":{"$gt":10},"$orderby":{"id":"ASC"}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("overrides the sort order of a cursor field", async () => {
            type Iterable = Pick<ITableMetadata1, "id">;
            type Filterable = Pick<ITableMetadata1, "id" | "str">;
            const query = new MrsBaseObjectQuery<ITableMetadata1, Filterable, [], Iterable>(
                schema, "/baz", { orderBy: { id: "DESC" }, cursor: { id: 10 } });

            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"$orderby":{"id":"ASC"},"id":{"$gt":10}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        it("accounts for multiple cursors", async () => {
            type Iterable = Pick<ITableMetadata1, "id" | "num">;
            const query = new MrsBaseObjectQuery<ITableMetadata1, unknown, [], Iterable>(
                schema, "/baz", { cursor: { id: 10, num: 20 } });

            await query.fetch();

            const searchParams = new URLSearchParams({
                q: '{"id":{"$gt":10},"$orderby":{"id":"ASC","num":"ASC"},"num":{"$gt":20}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.anything());
        });

        describe("that require authentication", () => {
            const username = "qux";
            const password = "quux";
            const authApp = "corge";

            describe("after authenticating using a MariaDB Internal auth app", () => {
                const vendorId = "0x31000000000000000000000000000000";

                beforeEach(async () => {
                    FetchMock
                        .push()
                        .push({
                            matchUrl: "/foo/authentication/login",
                            matchBody: JSON.stringify({ username, password, authApp, sessionType: "bearer" }),
                            response: JSON.stringify({ accessToken: "ABC" }),
                        });

                    const request = new MrsAuthenticate(schema.service, authApp, username, password, vendorId);
                    await request.submit();
                });

                afterEach(() => {
                    // reset session
                    delete service.session.accessToken;
                });

                it("includes the appropriate access token in the request", async () => {
                    const query = new MrsBaseObjectQuery<ITableMetadata1, unknown>(schema, "/baz");

                    await query.fetch();

                    expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz`, expect.objectContaining({
                        headers: {
                            "Authorization": "Bearer ABC",
                        },
                    }));
                });
            });
        });
    });

    describe("when creating a REST document", () => {
        const response: MrsDownstreamDocumentData<ITableMetadata1> = {
            id: 1,
            str: "qux",
            small: "123",
            large: "18446744073709551615",
            wide: "1.234",
            narrow: "1.23456789012345678",
            _metadata: {
                etag: "XYZ",
            },
            links: [{
                href: "http://localhost:8443/foo/bar/baz/1",
                rel: "self",
            }],
        };

        beforeEach(() => {
            const response = `{
                "id":1,
                "str": "qux",
                "small": 123,
                "large": 18446744073709551615,
                "wide": 1.234,
                "narrow": 1.23456789012345678,
                "_metadata": {
                    "etag": "XYZ"
                },
                "links": [{
                    "href": "http://localhost:8443/foo/bar/baz/1",
                    "rel": "self"
                }]
            }`;

            FetchMock.push({ response });
        });

        it("encodes the resource as a JSON string in a POST request body", async () => {
            const data = { id: 1, str: "qux" };
            const query = new MrsBaseObjectCreate<ITableMetadata1, unknown>(schema, "/baz", { data });
            await query.fetch();

            expect(fetch).toHaveBeenCalledWith("/foo/bar/baz", expect.objectContaining({
                method: "POST",
                body: JSON.stringify(data),
            }));
        });

        it("converts bigint values to string in the JSON request body", async () => {
            interface ITestDocument { big: BigInteger }
            const data: ITestDocument = { big: 123n };
            const query = new MrsBaseObjectCreate<ITestDocument, unknown>(schema, "/baz", { data });
            await query.fetch();

            expect(fetch).toHaveBeenCalledWith("/foo/bar/baz", expect.objectContaining({
                body: `{"big":"123"}`,
            }));
        });

        it("converts numeric values in the JSON response body to appropriate client-side types", async () => {
            const query = new MrsBaseObjectCreate<unknown, ITableMetadata1, never, ["large", "small"],
                ["narrow", "wide"]>(schema, "/baz", { data: {} }, { bigIntKeys: ["large", "small"],
                fixedPointKeys: ["narrow", "wide"] });
            const got = await query.fetch();

            expect(got).toHaveProperty("large", 18446744073709551615n);
            expect(got).toHaveProperty("narrow", "1.23456789012345678");
            expect(got).toHaveProperty("small", 123);
            expect(got).toHaveProperty("wide", 1.234);
        });

        it("metadata are not part of the JSON representation of an application resource instance",
            async () => {
                const query = new MrsBaseObjectCreate<ITableMetadata1, unknown>(schema, "/baz", { data: { id: 1,
                    str: "qux" } });
                const res = await query.fetch();
                const json = JSON.stringify(res);
                const got = JSON.parse(json) as ITableMetadata1;

                expect(got).not.toHaveProperty("_metadata");
                expect(got).not.toHaveProperty("links");
            });

        it("metadata are not enumerable in an application resource instance", async () => {
            const query = new MrsBaseObjectCreate<ITableMetadata1, unknown>(schema, "/baz", { data: { id: 1,
                str: "qux" } });
            const res = await query.fetch();
            const got = Object.keys(res);

            expect(got).not.toContain("_metadata");
            expect(got).not.toContain("links");
        });

        it("metadata are not iterable in an application resource instance", async () => {
            const query = new MrsBaseObjectCreate<ITableMetadata1, unknown>(schema, "/baz", { data: { id: 1,
                str: "qux" } });
            const res = await query.fetch();

            expect("_metadata" in res).toBeFalsy();
            expect("links" in res).toBeFalsy();
        });

        it("metadata are not writable in an application resource instance", async () => {
            const query = new MrsBaseObjectCreate<ITableMetadata1, unknown>(schema, "/baz", { data: { id: 1,
                str: "qux" } });
            const res = await query.fetch();

            expect(() => {
                res._metadata = { etag: "ZYX" };
            })
                .toThrowError('The "_metadata" property cannot be changed.');
            expect(() => {
                res.links = [];
            }).toThrowError('The "links" property cannot be changed.');
        });

        it("metadata are not removable from an application resource instance", async () => {
            const query = new MrsBaseObjectCreate<ITableMetadata1, unknown>(schema, "/baz", { data: { id: 1,
                str: "qux" } });
            const res = await query.fetch() as Omit<MrsDownstreamDocumentData<ITableMetadata1>, "_metadata" | "links">;

            expect(() => {
                delete res._metadata;
            }).toThrowError('The "_metadata" property cannot be deleted.');
            expect(() => {
                delete res.links;
            }).toThrowError('The "links" property cannot be deleted.');
        });

        it("metadata and database object fields are directly accessible in an application resource instance",
            async () => {
                const query = new MrsBaseObjectCreate<ITableMetadata1, unknown>(schema, "/baz", { data: { id: 1,
                    str: "qux" } });
                const res = await query.fetch();

                expect(res.id).toEqual(1);
                expect(res.str).toEqual("qux");
                expect(res._metadata).toBeDefined();
                expect(res.links).toBeDefined();
            });

        describe("when the server does not send back a GTID", () => {
            beforeEach(async () => {
                const query = new MrsBaseObjectCreate<ITableMetadata1, unknown>(schema, "/baz", { data: {
                    str: "qux" }});
                await query.fetch();
            });

            it("subsequent GET requests do not include the $asof operator if the application wants read consistency",
                async () => {
                    const query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 }, readOwnWrites: true });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });

            it("subsequent DELETE requests do not include the $asof operator if the application wants read consistency",
                async () => {
                    const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                        readOwnWrites: true });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });
        });

        describe("when the server sends back a GTID", () => {
            beforeEach(async () => {
                const response: MrsDownstreamDocumentData<ITableMetadata1> = {
                    id: 1,
                    str: "qux",
                    _metadata: {
                        etag: "XYZ",
                        gtid: "ABC",
                    },
                    links: [{
                        href: "http://localhost:8443/foo/bar/baz/1",
                        rel: "self",
                    }],
                };

                FetchMock.push({ response: JSON.stringify(response) });

                const query = new MrsBaseObjectCreate<ITableMetadata1, unknown>(schema, "/baz", { data: {
                    str: "qux" }});
                await query.fetch();
            });

            it("a later write that is answered without a GTID does not make the session forget it", async () => {
                // a delete that matches no row
                const remove = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 2 } });
                FetchMock.push({ response: JSON.stringify({ itemsDeleted: 0 }) });
                await remove.fetch();

                // a function that only reads
                const call = new MrsBaseObjectFunctionCall<{ name: string }, string>(schema, "/baz", { name: "foo" });
                FetchMock.push({ response: JSON.stringify({ result: "foo" }) });
                await call.fetch();

                // a document without a GTID
                const document = { id: 2, str: "quux", _metadata: { etag: "XYZ" }, links: [] };
                const create = new MrsBaseObjectCreate<ITableMetadata1, unknown>(schema, "/baz", { data: {
                    str: "quux" }});
                FetchMock.push({ response: JSON.stringify(document) });
                await create.fetch();

                const update = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz",
                    { data: { id: 2, str: "quux" } }, { identifierKeys: ["id"] });
                FetchMock.push({ response: JSON.stringify(document) });
                await update.fetch();

                const query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                    schema, "/baz", { where: { id: 1 }, readOwnWrites: true });
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"id":1,"$asof":"ABC"}' });
                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

            it("subsequent GET requests include the GTID if the application wants read consistency", async () => {
                const query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                    schema, "/baz", { where: { id: 1 }, readOwnWrites: true });
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"id":1,"$asof":"ABC"}' });
                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

            it("subsequent GET requests do not include the GTID if the application does not want read consistency",
                async () => {
                    let query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 } });
                    await query.fetch();

                    query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 }, readOwnWrites: false });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenNthCalledWith(2, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                    expect(fetch).toHaveBeenNthCalledWith(3, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });

            it("subsequent DELETE requests include the GTID if the application wants read consistency", async () => {
                const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                    readOwnWrites: true });
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"id":1,"$asof":"ABC"}' });
                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

            it("subsequent DELETE requests do not include the GTID if the application does not want read consistency",
                async () => {
                    let query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 } });
                    await query.fetch();

                    query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                        readOwnWrites: false });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenNthCalledWith(2, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                    expect(fetch).toHaveBeenNthCalledWith(3, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });
        });

        describe("in a REST object that requires authentication", () => {
            const username = "qux";
            const password = "quux";
            const authApp = "corge";

            describe("after authenticating using a MariaDB Internal auth app", () => {
                const vendorId = "0x31000000000000000000000000000000";

                beforeEach(async () => {
                    FetchMock
                        .push({ response: JSON.stringify(response) })
                        .push({
                            matchUrl: "/foo/authentication/login",
                            matchBody: JSON.stringify({ username, password, authApp, sessionType: "bearer" }),
                            response: JSON.stringify({ accessToken: "ABC" }),
                        });

                    const request = new MrsAuthenticate(schema.service, authApp, username, password, vendorId);
                    await request.submit();
                });

                afterEach(() => {
                    // reset session
                    delete service.session.accessToken;
                });

                it("includes the appropriate access token in the request", async () => {
                    const query = new MrsBaseObjectCreate<ITableMetadata1, unknown>(schema, "/baz", { data: {
                        str: "foobar" } });
                    await query.fetch();

                    expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz`, expect.objectContaining({
                        headers: {
                            "Authorization": "Bearer ABC",
                        },
                    }));
                });
            });
        });
    });

    describe("when updating a REST document", () => {
        const response = `{
            "id": 1,
            "str": "qux",
            "small": 123,
            "large": 18446744073709551615,
            "wide": 1.234,
            "narrow": 1.23456789012345678,
            "_metadata": {
                "etag": "XYZ"
            },
            "links": [{
                "href": "http://localhost:8443/foo/bar/baz/1",
                "rel": "self"
            }]
        }`;

        beforeEach(() => {
            FetchMock.push({ response });
        });

        it("encodes the resource as a JSON string in a PUT request body", async () => {
            const data: ITableMetadata1 = { id: 1, str: "qux" };
            const query = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz", { data }, {
                identifierKeys: ["id"] });
            await query.fetch();

            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz/${data.id}`, expect.objectContaining({
                method: "PUT",
                body: JSON.stringify(data),
            }));
        });

        it("converts bigint values to string in the JSON request body", async () => {
            interface ITestDocument { id: number, big: BigInteger }
            const data: ITestDocument = { id: 1, big: 123n };
            const query = new MrsBaseObjectUpdate<ITestDocument, unknown, ["id"]>(schema, "/baz", { data }, {
                identifierKeys: ["id"] });
            await query.fetch();

            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz/${data.id}`, expect.objectContaining({
                body: `{"id":1,"big":"123"}`,
            }));
        });

        it("converts numeric values in the JSON response body to appropriate client-side types", async () => {
            const query = new MrsBaseObjectUpdate<unknown, unknown, ["id"], ["large", "small"], ["narrow", "wide"]>(
                schema, "/baz", { data: {} }, { identifierKeys: ["id"], bigIntKeys: ["large", "small"],
                    fixedPointKeys: ["narrow", "wide"] });
            const got = await query.fetch();

            expect(got).toHaveProperty("large", 18446744073709551615n);
            expect(got).toHaveProperty("narrow", "1.23456789012345678");
            expect(got).toHaveProperty("small", 123);
            expect(got).toHaveProperty("wide", 1.234);
        });

        it("metadata are not part of the JSON representation of an application document instance", async () => {
            const query = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz",
                { data: { id: 1, str: "qux" } }, { identifierKeys: ["id"] });
            const res = await query.fetch();
            const json = JSON.stringify(res);
            const got = JSON.parse(json) as ITableMetadata1;

            expect(got).not.toHaveProperty("_metadata");
            expect(got).not.toHaveProperty("links");
        });

        it("metadata are not enumerable in an application document instance", async () => {
            const query = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz",
                { data: { id: 1, str: "qux" } }, { identifierKeys: ["id"] });
            const res = await query.fetch();
            const got = Object.keys(res);

            expect(got).not.toContain("_metadata");
            expect(got).not.toContain("links");
        });

        it("metadata are not iterable in an application document instance", async () => {
            const query = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz",
                { data: { id: 1, str: "qux" } }, { identifierKeys: ["id"] });
            const res = await query.fetch();

            expect("_metadata" in res).toBeFalsy();
            expect("links" in res).toBeFalsy();
        });

        it("metadata are not writable in an application document instance", async () => {
            const query = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz",
                { data: { id: 1, str: "qux" } }, { identifierKeys: ["id"] });
            const res = await query.fetch();

            expect(() => {
                res._metadata = { etag: "ZYX" };
            })
                .toThrowError('The "_metadata" property cannot be changed.');
            expect(() => {
                res.links = [];
            }).toThrowError('The "links" property cannot be changed.');
        });

        it("metadata are not removable from an application document instance", async () => {
            const query = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz",
                { data: { id: 1, str: "qux" } }, { identifierKeys: ["id"] });
            const res = await query.fetch() as Omit<MrsDownstreamDocumentData<ITableMetadata1>, "_metadata" | "links">;

            expect(() => {
                delete res._metadata;
            }).toThrowError('The "_metadata" property cannot be deleted.');
            expect(() => {
                delete res.links;
            }).toThrowError('The "links" property cannot be deleted.');
        });

        it("metadata and database object fields are directly accessible in an application document instance",
            async () => {
                const query = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz",
                    { data: { id: 1, str: "qux" } }, { identifierKeys: ["id"] });
                const res = await query.fetch();

                expect(res.id).toEqual(1);
                expect(res.str).toEqual("qux");
                expect(res._metadata).toBeDefined();
                expect(res.links).toBeDefined();
            });

        it("sends null as a value and not as a filter operator", async () => {
            const query = new MrsBaseObjectUpdate(schema, "/baz", { data: { id: 1, str: null, oneToOne: null } },
                { identifierKeys: ["id"] });
            await query.fetch();

            expect(fetch).toHaveBeenCalledWith("/foo/bar/baz/1", expect.objectContaining({
                body: JSON.stringify({ id: 1, str: null, oneToOne: null }),
            }));
        });

        describe("and the document has nested rows", () => {
            const stored = (etag: string, oneToMany: ITableMetadata2[]) => {
                return { id: 1, str: "a", oneToMany, _metadata: { etag } };
            };
            type Document = Omit<ITableMetadata1, "id"> & { update(): Promise<Document>; };

            it("sends all of them and takes over what is stored", async () => {
                FetchMock.push({ response: JSON.stringify({
                    items: [stored("v1", [{ id: 1, str: "x" }, { id: 2, str: "y" }])],
                }) });
                const document = (await new MrsBaseObjectQuery<Document, ITableMetadata1, never, never, ["id"]>(
                    schema, "/baz", undefined, { identifierKeys: ["id"] }).fetchOne())!;

                document.oneToMany!.shift();
                document.oneToMany![0].oneToOne = { str: "z" };
                document.oneToMany!.push({ str: "new" });

                const answer = [{ id: 2, str: "y", oneToOne: { id: 7, str: "z" } }, { id: 3, str: "new" }];
                FetchMock.push({ response: JSON.stringify(stored("v2", answer)) });
                const updated = await document.update();

                expect(fetch).toHaveBeenLastCalledWith("/foo/bar/baz/1", expect.objectContaining({
                    method: "PUT",
                    body: JSON.stringify(
                        stored("v1", [{ id: 2, str: "y", oneToOne: { str: "z" } }, { str: "new" }])),
                }));
                // the generated keys are part of the document now
                expect(document.oneToMany).toEqual(answer);
                expect(JSON.stringify(updated)).toEqual(JSON.stringify(document));

                // the next update is based on the new version
                document.oneToMany = [];
                FetchMock.push({ response: JSON.stringify(stored("v3", [])) });
                await document.update();

                expect(fetch).toHaveBeenLastCalledWith("/foo/bar/baz/1", expect.objectContaining({
                    body: JSON.stringify(stored("v2", [])),
                }));
            });
        });

        describe("and the document contains an etag", () => {
            beforeEach(() => {
                const response: MrsDownstreamDocumentListData<ITableMetadata1> = {
                    items: [{
                        id: 1,
                        str: "qux",
                        _metadata: {
                            etag: "XYZ",
                        },
                        links: [],
                    }],
                    count: 25,
                    hasMore: false,
                    offset: 0,
                    limit: 25,
                    links: [],
                };

                FetchMock.push({ response: JSON.stringify(response) });
            });

            it("includes the etag in subsequent updates to avoid mid-air collisions", async () => {
                const readQuery = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                    schema, "/baz", { where: { id: 1 } });
                const doc = await readQuery.fetchOne();

                const updateQuery = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz", {
                    data: doc as ITableMetadata1 }, { identifierKeys: ["id"] });
                await updateQuery.fetch();

                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz/${doc?.id}`, expect.objectContaining({
                    method: "PUT",
                    body: JSON.stringify({ id: doc?.id, str: doc?.str, _metadata: doc?._metadata }),
                }));
            });
        });

        describe("when the server does not send back a GTID", () => {
            beforeEach(async () => {
                const query = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz", {
                    data: { id: 1, str: "qux" } }, { identifierKeys: ["id"] });
                await query.fetch();
            });

            it("subsequent GET requests do not include the $asof operator if the application wants read consistency",
                async () => {
                    const query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 }, readOwnWrites: true });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });

            it("subsequent DELETE requests do not include the $asof operator if the application wants read consistency",
                async () => {
                    const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                        readOwnWrites: true });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });
        });

        describe("when the server sends back a GTID", () => {
            beforeEach(async () => {
                const response: MrsDownstreamDocumentData<ITableMetadata1> = {
                    id: 1,
                    str: "qux",
                    _metadata: {
                        etag: "XYZ",
                        gtid: "ABC",
                    },
                    links: [{
                        href: "http://localhost:8443/foo/bar/baz/1",
                        rel: "self",
                    }],
                };

                FetchMock.push({ response: JSON.stringify(response) });

                const query = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz", {
                    data: { id: 1, str: "qux" } }, { identifierKeys: ["id"] });
                await query.fetch();
            });

            it("subsequent GET requests include the GTID if the application wants read consistency", async () => {
                const query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                    schema, "/baz", { where: { id: 1 }, readOwnWrites: true });
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"id":1,"$asof":"ABC"}' });
                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

            it("subsequent GET requests do not include the GTID if the application does not want read consistency",
                async () => {
                    let query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 } });
                    await query.fetch();

                    query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 }, readOwnWrites: false });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenNthCalledWith(2, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                    expect(fetch).toHaveBeenNthCalledWith(3, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });

            it("subsequent DELETE requests include the GTID if the application wants read consistency", async () => {
                const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                    readOwnWrites: true });
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"id":1,"$asof":"ABC"}' });
                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

            it("subsequent DELETE requests do not include the GTID if the application does not want read consistency",
                async () => {
                    let query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 } });
                    await query.fetch();

                    query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                        readOwnWrites: false });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenNthCalledWith(2, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                    expect(fetch).toHaveBeenNthCalledWith(3, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });
        });

        describe("of a REST object that requires authentication", () => {
            const username = "qux";
            const password = "quux";
            const authApp = "corge";

            describe("after authenticating using a MariaDB Internal auth app", () => {
                const vendorId = "0x31000000000000000000000000000000";

                beforeEach(async () => {
                    FetchMock
                        .push({ response })
                        .push({
                            matchUrl: "/foo/authentication/login",
                            matchBody: JSON.stringify({ username, password, authApp, sessionType: "bearer" }),
                            response: JSON.stringify({ accessToken: "ABC" }),
                        });

                    const request = new MrsAuthenticate(schema.service, authApp, username, password, vendorId);
                    await request.submit();
                });

                afterEach(() => {
                    // reset session
                    delete service.session.accessToken;
                });

                it("includes the appropriate access token in the request", async () => {
                    const data: ITableMetadata1 = { id: 1, str: "qux" };
                    const query = new MrsBaseObjectUpdate<ITableMetadata1, unknown, ["id"]>(schema, "/baz", {
                        data }, { identifierKeys: ["id"] });
                    await query.fetch();

                    expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz/${data.id}`, expect.objectContaining({
                        body: JSON.stringify(data),
                        headers: {
                            "Authorization": "Bearer ABC",
                        },
                    }));
                });
            });
        });
    });

    describe("when deleting REST documents", () => {
        beforeEach(() => {
            FetchMock.push();
        });

        it("removes all records where a given field is NULL", async () => {
            const query = new MrsBaseObjectDelete<{ maybe: number | null }>(schema, "/baz", { where: { maybe: null }});
            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"maybe":{"$null":null}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.objectContaining({
                method: "DELETE",
            }));
        });

        it("removes all records where a given field is not NULL", async () => {
            const query = new MrsBaseObjectDelete<{ maybe: number | null }>(schema, "/baz", { where: { maybe: {
                not: null }}});
            await query.fetch();

            const searchParams = new URLSearchParams({ q: '{"maybe":{"$notnull":null}}' });
            expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`, expect.objectContaining({
                method: "DELETE",
            }));
        });

        describe("when the server does not send back a GTID", () => {
            beforeEach(async () => {
                const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 }});
                await query.fetch();
            });

            it("subsequent GET requests do not include the $asof operator if the application wants read consistency",
                async () => {
                    const query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 }, readOwnWrites: true });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });

            it("subsequent DELETE requests do not include the $asof operator if the application wants read consistency",
                async () => {
                    const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                        readOwnWrites: true });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });
        });

        describe("when the server sends back a GTID", () => {
            beforeEach(async () => {
                const response: IMrsDeleteResult = {
                    itemsDeleted: 1,
                    _metadata: {
                        gtid: "ABC",
                    },
                };

                FetchMock.push({ response: JSON.stringify(response) });

                const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 }});
                await query.fetch();
            });

            it("subsequent GET requests include the GTID if the application wants read consistency", async () => {
                const query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                    schema, "/baz", { where: { id: 1 }, readOwnWrites: true });
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"id":1,"$asof":"ABC"}' });
                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

            it("subsequent GET requests do not include the GTID if the application does not want read consistency",
                async () => {
                    let query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 } });
                    await query.fetch();

                    query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 }, readOwnWrites: false });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenNthCalledWith(2, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                    expect(fetch).toHaveBeenNthCalledWith(3, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });

            it("subsequent DELETE requests include the GTID if the application wants read consistency", async () => {
                const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                    readOwnWrites: true });
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"id":1,"$asof":"ABC"}' });
                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

            it("subsequent DELETE requests do not include the GTID if the application does not want read consistency",
                async () => {
                    let query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 } });
                    await query.fetch();

                    query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                        readOwnWrites: false });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenNthCalledWith(2, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                    expect(fetch).toHaveBeenNthCalledWith(3, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });
        });

        describe("of a REST object that requires authentication", () => {
            const username = "qux";
            const password = "quux";
            const authApp = "corge";

            describe("after authenticating using a MariaDB Internal auth app", () => {
                const vendorId = "0x31000000000000000000000000000000";

                beforeEach(async () => {
                    FetchMock
                        .push()
                        .push({
                            matchUrl: "/foo/authentication/login",
                            matchBody: JSON.stringify({ username, password, authApp, sessionType: "bearer" }),
                            response: JSON.stringify({ accessToken: "ABC" }),
                        });

                    const request = new MrsAuthenticate(schema.service, authApp, username, password, vendorId);
                    await request.submit();
                });

                afterEach(() => {
                    // reset session
                    delete service.session.accessToken;
                });

                it("includes the appropriate access token in the request", async () => {
                    const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 } });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                        expect.objectContaining({
                            headers: {
                                "Authorization": "Bearer ABC",
                            },
                        }));
                });
            });
        });
    });

    describe("when calling a REST function", () => {
        beforeEach(() => {
            FetchMock.push();
        });

        describe("a value of an input parameter", () => {
            it("is encoded in a JSON string embedded in a POST request body", async () => {
                interface IInputParameters { name: string }
                const args: IInputParameters = { name: "foobar" };
                const query = new MrsBaseObjectFunctionCall<IInputParameters, string>(schema, "/baz", args);
                await query.fetch();

                expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz`, expect.objectContaining({
                    method: "POST",
                    body: JSON.stringify(args),
                }));
            });

            it("is converted to a string if it is a bigint", async () => {
                interface ITestInputParams { big: BigInteger }
                const query = new MrsBaseObjectFunctionCall<ITestInputParams, unknown, ["big"]>(
                    schema, "/baz", { big: 123n });

                await query.fetch();

                expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz`, expect.objectContaining({
                    body: `{"big":"123"}`,
                }));
            });
        });

        describe("a lossless value of a BIGINT result", () => {
            beforeEach(() => {
                FetchMock.push({ response: `{"result":123}` });
            });

            it("is converted to a number", async () => {
                const query = new MrsBaseObjectFunctionCall<unknown, unknown, ["result"]>(schema, "/baz", undefined, {
                    bigIntKeys: ["result"]
                });
                const got = await query.fetch();

                expect(got).toHaveProperty("result", 123);
            });
        });

        describe("a lossy value of a BIGINT result", () => {
            beforeEach(() => {
                FetchMock.push({ response: `{"result":18446744073709551615}` });
            });

            it("is converted to a BigInt", async () => {
                const query = new MrsBaseObjectFunctionCall<unknown, unknown, ["result"]>(schema, "/baz", undefined, {
                    bigIntKeys: ["result"]
                });
                const got = await query.fetch();

                expect(got).toHaveProperty("result", 18446744073709551615n);
            });
        });

        describe("a lossless value of a DECIMAL/NUMERIC result", () => {
            beforeEach(() => {
                FetchMock.push({ response: `{"result":1.234}` });
            });

            it("is converted to a number", async () => {
                const query = new MrsBaseObjectFunctionCall<unknown, unknown, never, ["result"]>(
                    schema, "/baz", undefined, { fixedPointKeys: ["result"] });
                const got = await query.fetch();

                expect(got).toHaveProperty("result", 1.234);
            });
        });

        describe("a lossy value of a DECIMAL/NUMERIC result", () => {
            beforeEach(() => {
                FetchMock.push({ response: `{"result":1.23456789012345678}` });
            });

            it("is converted to a string", async () => {
                const query = new MrsBaseObjectFunctionCall<unknown, unknown, never, ["result"]>(
                    schema, "/baz", undefined, { fixedPointKeys: ["result"] });
                const got = await query.fetch();

                expect(got).toHaveProperty("result", "1.23456789012345678");
            });
        });

        describe("transactional metadata", () => {
            beforeEach(() => {
                const response: IMrsFunctionResponse<string> = { result: "foo", _metadata: { gtid: "bar" } };
                FetchMock.push({ response: JSON.stringify(response) });
            });

            it("are not part of the JSON representation of the function result", async () => {
                const query = new MrsBaseObjectFunctionCall<{ name: string }, string>(schema, "/baz", { name: "foo", });
                const result = await query.fetch();

                expect(JSON.stringify(result)).toEqual('{"result":"foo"}');
            });

            it("are not enumerable in the function result", async () => {
                const query = new MrsBaseObjectFunctionCall<{ name: string }, string>(schema, "/baz", { name: "foo" });
                const result = await query.fetch();

                expect(Object.keys(result)).toEqual(["result"]);
            });

            it("are not iterable in the function result", async () => {
                const query = new MrsBaseObjectFunctionCall<{ name: string }, string>(schema, "/baz", { name: "foo" });
                const result = await query.fetch();

                expect("_metadata" in result).toBeFalsy();
            });

            it("are not writable in the function result", async () => {
                const query = new MrsBaseObjectFunctionCall<{ name: string }, string>(schema, "/baz", { name: "foo" });
                const result = await query.fetch();

                expect(() => {
                    result._metadata = { gtid: "qux" };
                })
                    .toThrowError('The "_metadata" property cannot be changed.');
            });

            it("are not removable from the function result", async () => {
                const query = new MrsBaseObjectFunctionCall<{ name: string }, string>(schema, "/baz", { name: "foo" });
                const result = await query.fetch();

                expect(() => {
                    delete result._metadata;
                }).toThrowError('The "_metadata" property cannot be deleted.');
            });

            it("are directly accessible in the function result", async () => {
                const query = new MrsBaseObjectFunctionCall<{ name: string }, string>(schema, "/baz", { name: "foo" });
                const result = await query.fetch();

                expect(result._metadata?.gtid).toEqual("bar");
            });
        });

        describe("if the server does not send back a GTID", () => {
            beforeEach(async () => {
                const response: IMrsFunctionResponse<string> = { result: "foo" };
                FetchMock.push({ response: JSON.stringify(response) });

                const query = new MrsBaseObjectFunctionCall<{ name: string }, string>(schema, "/baz", { name: "foo" });
                await query.fetch();
            });

            it("subsequent GET requests do not include the $asof operator if the application wants read consistency",
                async () => {
                    const query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 }, readOwnWrites: true });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });

            it("subsequent DELETE requests do not include the $asof operator if the application wants read consistency",
                async () => {
                    const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                        readOwnWrites: true });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });
        });

        describe("if the server sends back a GTID", () => {
            beforeEach(async () => {
                const response: IMrsFunctionResponse<string> = {
                    result: "foo",
                    _metadata: {
                        gtid: "ABC",
                    },
                };

                FetchMock.push({ response: JSON.stringify(response) });

                const query = new MrsBaseObjectFunctionCall<{ name: string }, string>(schema, "/baz", { name: "foo" });
                await query.fetch();
            });

            it("subsequent GET requests include the GTID if the application wants read consistency", async () => {
                const query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                    schema, "/baz", { where: { id: 1 }, readOwnWrites: true });
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"id":1,"$asof":"ABC"}' });
                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

            it("subsequent GET requests do not include the GTID if the application does not want read consistency",
                async () => {
                    let query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 } });
                    await query.fetch();

                    query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 }, readOwnWrites: false });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenNthCalledWith(2, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                    expect(fetch).toHaveBeenNthCalledWith(3, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });

            it("subsequent DELETE requests include the GTID if the application wants read consistency", async () => {
                const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                    readOwnWrites: true });
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"id":1,"$asof":"ABC"}' });
                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

            it("subsequent DELETE requests do not include the GTID if the application does not want read consistency",
                async () => {
                    let query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 } });
                    await query.fetch();

                    query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                        readOwnWrites: false });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenNthCalledWith(2, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                    expect(fetch).toHaveBeenNthCalledWith(3, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });
        });

        describe("that requires authentication", () => {
            const username = "qux";
            const password = "quux";
            const authApp = "corge";

            describe("after authenticating using a MariaDB Internal auth app", () => {
                const vendorId = "0x31000000000000000000000000000000";

                beforeEach(async () => {
                    FetchMock
                        .push()
                        .push({
                            matchUrl: "/foo/authentication/login",
                            matchBody: JSON.stringify({ username, password, authApp, sessionType: "bearer" }),
                            response: JSON.stringify({ accessToken: "ABC" }),
                        });

                    const request = new MrsAuthenticate(schema.service, authApp, username, password, vendorId);
                    await request.submit();
                });

                afterEach(() => {
                    // reset session
                    delete service.session.accessToken;
                });

                it("includes the appropriate access token in the request", async () => {
                    const query = new MrsBaseObjectFunctionCall<{ name: string }, string>(schema, "/baz", {
                        name: "foo" });
                    await query.fetch();

                    expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz`, expect.objectContaining({
                        headers: {
                            "Authorization": "Bearer ABC",
                        },
                    }));
                });
            });
        });
    });

    describe("when calling a REST procedure", () => {
        describe("a value of an input parameter", () => {
            beforeEach(() => {
                const response: IMrsProcedureResponse<unknown, unknown> = { resultSets: [] };
                FetchMock.push({ response: JSON.stringify(response) });
            });

            it("is encoded in a JSON string embedded in a POST request body", async () => {
                interface IInputParameters { firstName: string, lastName: string }
                const args: IInputParameters = { firstName: "foo", lastName: "bar" };
                const query = new MrsBaseObjectProcedureCall<IInputParameters, { name: string },
                    JsonObject>(schema, "/baz", args);

                await query.fetch();

                expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz`, expect.objectContaining({
                    method: "POST",
                    body: JSON.stringify(args),
                }));
            });

            it("is converted to a string if it is a bigint", async () => {
                interface ITestInputParams { big: BigInteger }
                const query = new MrsBaseObjectProcedureCall<ITestInputParams, unknown, {}, ["big"]>(
                    schema, "/baz", { big: 123n });

                await query.fetch();

                expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz`, expect.objectContaining({
                    body: `{"big":"123"}`,
                }));
            });
        });

        describe("a value of an output parameter", () => {
            interface ITestOutParams {
                large: string;
                narrow: string;
                small: string;
                wide: string;
            }

            beforeEach(() => {
                const response = `{
                    "outParameters": {
                        "large": 18446744073709551615,
                        "narrow": 1.23456789012345678,
                        "small": 123,
                        "wide": 1.234
                    },
                    "resultSets": []
                }`;

                FetchMock.push({ response });
            });

            it("is converted to an appropriate client-side type", async () => {
                const query = new MrsBaseObjectProcedureCall<ITestOutParams, unknown, JsonObject, ["large", "small"],
                    ["narrow", "wide"]>(schema, "/baz", undefined, { bigIntKeys: ["large", "small"],
                    fixedPointKeys: ["narrow", "wide"] });
                const got = await query.fetch();

                expect(got.outParameters).toHaveProperty("large", 18446744073709551615n);
                expect(got.outParameters).toHaveProperty("narrow", "1.23456789012345678");
                expect(got.outParameters).toHaveProperty("small", 123);
                expect(got.outParameters).toHaveProperty("wide", 1.234);
            });
        });

        describe("transactional and column metadata", () => {
            beforeEach(() => {
                const response: IMrsProcedureResponse<{ name: string }, {}> = {
                    resultSets: [{
                        type: "IMrsProcedureResultSet1",
                        items: [{
                            name: "foobar",
                        }],
                        _metadata: {
                            columns: [{
                                name: "qux",
                                type: "VARCHAR(3)",
                            }],
                        },
                    }],
                    _metadata: {
                        gtid: "baz",
                    },
                };

                FetchMock.push({ response: JSON.stringify(response) });
            });

            it("are not part of the JSON representation of the function result", async () => {
                const query = new MrsBaseObjectProcedureCall<{ firstName: string, lastName: string }, { name: string },
                    JsonObject>(schema, "/baz", { firstName: "foo", lastName: "bar" });
                const result = await query.fetch();

                expect(JSON.stringify(result))
                    .toEqual('{"resultSets":[{"type":"IMrsProcedureResultSet1","items":[{"name":"foobar"}]}]}');
            });

            it("are not enumerable in the function result", async () => {
                const query = new MrsBaseObjectProcedureCall<{ firstName: string, lastName: string }, { name: string },
                    JsonObject>(schema, "/baz", { firstName: "foo", lastName: "bar" });
                const result = await query.fetch();

                expect(Object.keys(result)).toEqual(["resultSets"]);
                expect(Object.keys(result.resultSets[0])).toEqual(["type", "items"]);
            });

            it("are not iterable in the function result", async () => {
                const query = new MrsBaseObjectProcedureCall<{ firstName: string, lastName: string }, { name: string },
                    JsonObject>(schema, "/baz", { firstName: "foo", lastName: "bar" });
                const result = await query.fetch();

                expect("_metadata" in result).toBeFalsy();
                expect("_metadata" in result.resultSets[0]).toBeFalsy();
            });

            it("are not writable in the function result", async () => {
                const query = new MrsBaseObjectProcedureCall<{ firstName: string, lastName: string }, { name: string },
                    JsonObject>(schema, "/baz", { firstName: "foo", lastName: "bar" });
                const result = await query.fetch();

                expect(() => {
                    result._metadata = { gtid: "qux" };
                })
                    .toThrowError('The "_metadata" property cannot be changed.');

                expect(() => {
                    result.resultSets[0]._metadata = { gtid: "qux" };
                })
                    .toThrowError('The "_metadata" property cannot be changed.');
            });

            it("are not removable from the function result", async () => {
                const query = new MrsBaseObjectProcedureCall<{ firstName: string, lastName: string }, { name: string },
                    JsonObject>(schema, "/baz", { firstName: "foo", lastName: "bar" });
                const result = await query.fetch();

                expect(() => {
                    delete result._metadata;
                })
                    .toThrowError('The "_metadata" property cannot be deleted.');

                expect(() => {
                    delete result.resultSets[0]._metadata;
                })
                    .toThrowError('The "_metadata" property cannot be deleted.');
            });

            it("are directly accessible in the function result", async () => {
                const query = new MrsBaseObjectProcedureCall<{ firstName: string, lastName: string }, { name: string },
                    JsonObject>(schema, "/baz", { firstName: "foo", lastName: "bar" });
                const result = await query.fetch();

                expect(result._metadata?.gtid).toEqual("baz");

                expect(result.resultSets[0]._metadata).toBeTypeOf("object");

                expect(result.resultSets[0]._metadata).toHaveProperty("columns", [{name: "qux", type: "VARCHAR(3)"}]);
            });
        });

        describe("if the server does not send back a GTID", () => {
            beforeEach(async () => {
                const response: IMrsProcedureResponse<unknown, unknown> = { resultSets: [] };
                FetchMock.push({ response: JSON.stringify(response) });

                const query = new MrsBaseObjectProcedureCall<{ firstName: string, lastName: string }, { name: string },
                    JsonObject>(schema, "/baz", { firstName: "foo", lastName: "bar" });
                await query.fetch();
            });

            it("subsequent GET requests do not include the $asof operator if the application wants read consistency",
                async () => {
                    const query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 }, readOwnWrites: true });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });

            it("subsequent DELETE requests do not include the $asof operator if the application wants read consistency",
                async () => {
                    const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                        readOwnWrites: true });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });
        });

        describe("if the server sends back a GTID", () => {
            beforeEach(async () => {
                const response: IMrsProcedureResponse<{ name: string }, {}> = {
                    resultSets: [],
                    _metadata: {
                        gtid: "ABC",
                    },
                };

                FetchMock.push({ response: JSON.stringify(response)} );

                const query = new MrsBaseObjectProcedureCall<{ firstName: string, lastName: string }, { name: string },
                    JsonObject>(schema, "/baz", { firstName: "foo", lastName: "bar" });
                await query.fetch();
            });

            it("subsequent GET requests include the GTID if the application wants read consistency", async () => {
                const query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                    schema, "/baz", { where: { id: 1 }, readOwnWrites: true });
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"id":1,"$asof":"ABC"}' });
                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

            it("subsequent GET requests do not include the GTID if the application does not want read consistency",
                async () => {
                    let query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 } });
                    await query.fetch();

                    query = new MrsBaseObjectQuery<ITableMetadata1, Pick<ITableMetadata1, "id">>(
                        schema, "/baz", { where: { id: 1 }, readOwnWrites: false });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenNthCalledWith(2, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                    expect(fetch).toHaveBeenNthCalledWith(3, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });

            it("subsequent DELETE requests include the GTID if the application wants read consistency", async () => {
                const query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                    readOwnWrites: true });
                await query.fetch();

                const searchParams = new URLSearchParams({ q: '{"id":1,"$asof":"ABC"}' });
                expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz?${searchParams.toString()}`,
                    expect.anything());
            });

            it("subsequent DELETE requests do not include the GTID if the application does not want read consistency",
                async () => {
                    let query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 } });
                    await query.fetch();

                    query = new MrsBaseObjectDelete<ITableMetadata1>(schema, "/baz", { where: { id: 1 },
                        readOwnWrites: false });
                    await query.fetch();

                    const searchParams = new URLSearchParams({ q: '{"id":1}' });
                    // first call is on beforeEach
                    expect(fetch).toHaveBeenNthCalledWith(2, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                    expect(fetch).toHaveBeenNthCalledWith(3, `/foo/bar/baz?${searchParams.toString()}`,
                        expect.anything());
                });
        });

        describe("that requires authentication", () => {
            const username = "qux";
            const password = "quux";
            const authApp = "corge";

            describe("after authenticating using a MariaDB Internal auth app", () => {
                const vendorId = "0x31000000000000000000000000000000";

                beforeEach(async () => {
                    const response: IMrsProcedureResponse<unknown, unknown> = {
                        resultSets: [],
                    };

                    FetchMock
                        .push({ response: JSON.stringify(response) })
                        .push({
                            matchUrl: "/foo/authentication/login",
                            matchBody: JSON.stringify({ username, password, authApp, sessionType: "bearer" }),
                            response: JSON.stringify({ accessToken: "ABC" }),
                        });

                    const request = new MrsAuthenticate(schema.service, authApp, username, password, vendorId);
                    await request.submit();
                });

                afterEach(() => {
                    // reset session
                    delete service.session.accessToken;
                });

                it("includes the appropriate access token in the request", async () => {
                    const query = new MrsBaseObjectProcedureCall<{ firstName: string, lastName: string }, {
                        name: string }, JsonObject>(schema, "/baz", { firstName: "foo", lastName: "bar" });
                    await query.fetch();

                    expect(fetch).toHaveBeenCalledWith(`/foo/bar/baz`, expect.objectContaining({
                        headers: {
                            "Authorization": "Bearer ABC",
                        },
                    }));
                });
            });
        });
    });

    describe("when retrieving custom resource metadata", () => {
        const metadata = { name: "foobar" };

        describe("for a REST service", () => {
            beforeEach(() => {
                FetchMock.push({
                    matchUrl: "/foo/_metadata",
                    response: JSON.stringify(metadata),
                });
            });

            it("returns a plain JavaScript object with the metadata", async () => {
                expect(await service.getMetadata()).to.deep.equal(metadata);
            });
        });

        describe("for a REST schema", () => {
            describe("that requires authentication", () => {
                describe("and the client is authenticated", () => {
                    beforeEach(async () => {
                        FetchMock
                            .push({ matchUrl: "/foo/bar/_metadata", response: JSON.stringify(metadata) })
                            .push({
                                matchUrl: "/foo/authentication/login",
                                response: JSON.stringify({ accessToken: "ABC" }),
                            });

                        // specify a valid vendor id to avoid the additional round-trip to retrieve auth apps
                        const request = new MrsAuthenticate(schema.service, "qux", "quux", "biz",
                            "0x31000000000000000000000000000000");
                        await request.submit();
                    });

                    afterEach(() => {
                        // reset session
                        delete service.session.accessToken;
                    });

                    it("includes the appropriate access token in the request", async () => {
                        await schema.getMetadata();

                        expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/_metadata`, expect.objectContaining({
                            headers: {
                                "Authorization": "Bearer ABC",
                            },
                        }));
                    });

                    it("returns a plain JavaScript object with the metadata", async () => {
                        expect(await schema.getMetadata()).to.deep.equal(metadata);
                    });
                });

                describe("and the client is not authenticated", () => {
                    beforeEach(() => {
                        FetchMock.push({ matchUrl: "/foo/bar/_metadata", statusCode: 401 });
                    });

                    it("yields an authentication error", async () => {
                        await expect(async () => {
                            await schema.getMetadata();
                        }).rejects.toThrowError(
                            "Not authenticated. Please authenticate first before accessing the path " +
                            "/foo/bar/_metadata.");
                    });
                });
            });

            describe("that does not require authentication", () => {
                beforeEach(() => {
                    FetchMock.push({ matchUrl: "/foo/bar/_metadata", response: JSON.stringify(metadata) });
                });

                it("returns a plain JavaScript object with the metadata", async () => {
                    expect(await schema.getMetadata()).to.deep.equal(metadata);
                });
            });
        });

        describe("for a REST object", () => {
            const restObject = new MrsBaseObject(schema, "/baz");

            describe("that requires authentication", () => {
                describe("and the client is authenticated", () => {
                    beforeEach(async () => {
                        FetchMock
                            .push({ matchUrl: "/foo/bar/baz/_metadata", response: JSON.stringify(metadata) })
                            .push({
                                matchUrl: "/foo/authentication/login",
                                response: JSON.stringify({ accessToken: "ABC" }),
                            });

                        // specify a valid vendor id to avoid the additional round-trip to retrieve auth apps
                        const request = new MrsAuthenticate(schema.service, "qux", "quux", "biz",
                            "0x31000000000000000000000000000000");
                        await request.submit();
                    });

                    afterEach(() => {
                        // reset session
                        delete service.session.accessToken;
                    });

                    it("includes the appropriate access token in the request", async () => {
                        await restObject.getMetadata();

                        expect(fetch).toHaveBeenLastCalledWith(`/foo/bar/baz/_metadata`, expect.objectContaining({
                            headers: {
                                "Authorization": "Bearer ABC",
                            },
                        }));
                    });

                    it("returns a plain JavaScript object with the metadata", async () => {
                        expect(await restObject.getMetadata()).to.deep.equal(metadata);
                    });
                });

                describe("and the client is not authenticated", () => {
                    beforeEach(() => {
                        FetchMock.push({ matchUrl: "/foo/bar/baz/_metadata", statusCode: 401 });
                    });

                    it("yields an authentication error", async () => {
                        await expect(async () => {
                            await restObject.getMetadata();
                        }).rejects.toThrowError(
                            "Not authenticated. Please authenticate first before accessing the path " +
                            "/foo/bar/baz/_metadata.");
                    });
                });
            });

            describe("that does not require authentication", () => {
                beforeEach(() => {
                    FetchMock.push({ matchUrl: "/foo/bar/baz/_metadata", response: JSON.stringify(metadata) });
                });

                it("returns a plain JavaScript object with the metadata", async () => {
                    expect(await restObject.getMetadata()).to.deep.equal(metadata);
                });
            });
        });
    });
});
