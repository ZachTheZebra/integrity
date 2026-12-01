"""Create the Coop item types, API key, and actions the bridge demo needs.

Field names match Coop's GraphQL schema: CreateUserItemTypeInput,
CreateContentItemTypeInput, CreateApiKeyInput, RotateApiKeyInput, and
CreateActionInput. Item type ids and action ids are assigned by Coop.
"""

import json
import os
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

ITEM_FIELDS = (
    {"name": "text", "type": "STRING", "required": False},
    {"name": "authorId", "type": "STRING", "required": False},
    {"name": "note", "type": "STRING", "required": False},
    {"name": "reporterCount", "type": "NUMBER", "required": False},
)
# The Coop server reaches the bridge by compose service name, not its own localhost.
BRIDGE_CALLBACK_URL = "http://bridge:8000/coop/actions"
API_KEY_NAME = "integrity"
_SURFACES = ("message", "person", "club")
_ACTIONS = (
    ("Allow", "COOP_ACTION_ALLOW", ("message", "person", "club")),
    ("Remove", "COOP_ACTION_REMOVE", ("message",)),
    ("Suspend", "COOP_ACTION_SUSPEND", ("message", "person")),
    (
        "Suspend and remove content",
        "COOP_ACTION_SUSPEND_REMOVE",
        ("message", "person"),
    ),
)


class UrllibGraph:
    def __init__(self, base_url: str, timeout: float = 30) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(CookieJar())
        )

    def graphql(self, query: str, variables: dict | None = None) -> dict:
        payload = {"query": query}
        if variables is not None:
            payload["variables"] = variables
        request = urllib.request.Request(
            self.base_url + "/api/v1/graphql",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.opener.open(request, timeout=self.timeout) as response:
            body = json.loads(response.read().decode())
        if body.get("errors"):
            raise RuntimeError(body["errors"][0].get("message", "graphql"))
        data = body.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("graphql")
        return data

    def login(self, email: str, password: str) -> None:
        result = self.graphql(
            """
            mutation SetupLogin($input: LoginInput!) {
              login(input: $input) {
                __typename
                ... on Error { title detail }
              }
            }
            """,
            {"input": {"email": email, "password": password, "remember": False}},
        )
        login = result["login"]
        if login.get("__typename") != "LoginSuccessResponse":
            raise RuntimeError(login.get("detail") or login.get("title") or "login")


def provision(graphql, *, callback_url: str = BRIDGE_CALLBACK_URL) -> dict[str, str]:
    me = graphql(
        """
        query SetupMe {
          me { id orgId }
        }
        """
    )["me"]
    org = graphql(
        """
        query SetupOrg($id: ID!) {
          org(id: $id) {
            itemTypes {
              __typename
              ... on ItemTypeBase { id name }
            }
            actions {
              __typename
              ... on ActionBase { id name }
            }
          }
        }
        """,
        {"id": me["orgId"]},
    )["org"]
    type_ids = {
        item["name"]: item["id"]
        for item in org["itemTypes"]
        if item["name"] in _SURFACES
    }
    for kind, name in (("user", "person"), ("content", "message"), ("content", "club")):
        if name in type_ids:
            continue
        type_ids[name] = _create_item_type(graphql, kind, name)
    api_key = _api_key(graphql)
    action_ids = {action["name"]: action["id"] for action in org["actions"]}
    env = {"COOP_API_KEY": api_key}
    for name, env_name, surfaces in _ACTIONS:
        action_id = action_ids.get(name)
        if action_id is None:
            action_id = _create_action(
                graphql,
                name=name,
                item_type_ids=[type_ids[surface] for surface in surfaces],
                callback_url=callback_url,
            )
        env[env_name] = action_id
    env["COOP_ITEM_TYPE_MESSAGE"] = type_ids["message"]
    env["COOP_ITEM_TYPE_PERSON"] = type_ids["person"]
    env["COOP_ITEM_TYPE_CLUB"] = type_ids["club"]
    return env


def _create_item_type(graphql, kind: str, name: str) -> str:
    if kind == "user":
        mutation = "createUserItemType"
        input_type = "CreateUserItemTypeInput"
        success = "MutateUserTypeSuccessResponse"
    else:
        mutation = "createContentItemType"
        input_type = "CreateContentItemTypeInput"
        success = "MutateContentTypeSuccessResponse"
    result = graphql(
        f"""
        mutation SetupCreateItemType($input: {input_type}!) {{
          {mutation}(input: $input) {{
            __typename
            ... on {success} {{ data {{ id }} }}
            ... on Error {{ title detail }}
          }}
        }}
        """,
        {
            "input": {
                "name": name,
                "description": name,
                "fields": [dict(field) for field in ITEM_FIELDS],
                "fieldRoles": {},
            }
        },
    )[mutation]
    return _success_id(result, success)


def _api_key(graphql) -> str:
    keys = graphql(
        """
        query SetupApiKeys {
          apiKeys { id name isActive }
        }
        """
    )["apiKeys"]
    existing = next(
        (key for key in keys if key["name"] == API_KEY_NAME and key["isActive"]),
        None,
    )
    if existing is None:
        created = graphql(
            """
            mutation SetupCreateApiKey($input: CreateApiKeyInput!) {
              createApiKey(input: $input) {
                __typename
                ... on CreateApiKeySuccessResponse { apiKey }
                ... on Error { title detail }
              }
            }
            """,
            {
                "input": {
                    "name": API_KEY_NAME,
                    "description": "Used by the integrity bridge",
                }
            },
        )["createApiKey"]
        if created.get("__typename") != "CreateApiKeySuccessResponse":
            raise RuntimeError(created.get("detail") or created.get("title") or "api key")
        return created["apiKey"]
    rotated = graphql(
        """
        mutation SetupRotateApiKey($input: RotateApiKeyInput!) {
          rotateApiKey(input: $input) {
            __typename
            ... on RotateApiKeySuccessResponse { apiKey }
            ... on Error { title detail }
          }
        }
        """,
        {"input": {"id": existing["id"]}},
    )["rotateApiKey"]
    if rotated.get("__typename") != "RotateApiKeySuccessResponse":
        raise RuntimeError(rotated.get("detail") or rotated.get("title") or "api key")
    return rotated["apiKey"]


def _create_action(graphql, *, name: str, item_type_ids: list[str], callback_url: str) -> str:
    result = graphql(
        """
        mutation SetupCreateAction($input: CreateActionInput!) {
          createAction(input: $input) {
            __typename
            ... on MutateActionSuccessResponse { data { id } }
            ... on Error { title detail }
          }
        }
        """,
        {
            "input": {
                "name": name,
                "description": name,
                "itemTypeIds": item_type_ids,
                "callbackUrl": callback_url,
            }
        },
    )["createAction"]
    return _success_id(result, "MutateActionSuccessResponse")


def _success_id(result: dict, success: str) -> str:
    if result.get("__typename") != success:
        raise RuntimeError(result.get("detail") or result.get("title") or success)
    return result["data"]["id"]


def main() -> None:
    password = os.environ.get("COOP_ADMIN_PASSWORD", "")
    if password == "":
        raise SystemExit("COOP_ADMIN_PASSWORD is required")
    email = os.environ.get("COOP_ADMIN_EMAIL", "admin@coop.local")
    base = os.environ.get("COOP_URL", "http://127.0.0.1:8080")
    callback = os.environ.get("COOP_CALLBACK_URL", BRIDGE_CALLBACK_URL)
    client = UrllibGraph(base)
    client.login(email, password)
    for key, value in provision(client.graphql, callback_url=callback).items():
        print(f"{key}={value}")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise SystemExit(f"coop failed: {error.code} {detail}") from error
    except (urllib.error.URLError, RuntimeError, TimeoutError, json.JSONDecodeError) as error:
        raise SystemExit(str(error)) from error
