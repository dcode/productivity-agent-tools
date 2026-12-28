"""Tests for ordering several catalog items as one request, through the cart."""

import asyncio
import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult
from pydantic import JsonValue

from productivity_agent_tools.payload import text
from productivity_agent_tools.server import Connected, build_server
from productivity_agent_tools.servicenow.cart import CartLine, cart_lines
from productivity_agent_tools.servicenow.client import ServiceNow
from tests.test_servicenow import (
    BASE,
    CATALOG,
    FORM_ID,
    ITEM_ID,
    PORTAL_ITEM,
    SOFTWARE_ITEM,
    FakeServiceNow,
    call,
    make_api,
    portal_page,
    servicenow_settings,
)

CART = "/api/sn_sc/servicecatalog/cart"
OTHER_ID = "d" * 32
PHONE = {"Phone": "555-0100"}
RUFF = {"justification": "Linting", "platform": "macOS"} | PHONE
GO = {"justification": "Go work", "platform": "macOS"} | PHONE
TWO: dict[str, object] = {
    "items": [{"item": ITEM_ID, "answers": RUFF}, {"item": ITEM_ID, "answers": GO, "quantity": 2}]
}

UNANSWERED: dict[str, object] = {"items": [{"item": ITEM_ID}, {"item": ITEM_ID, "quantity": 2}]}


class CartServiceNow(FakeServiceNow):
    """An instance with a cart, whose answers can be made to fail or look different."""

    def __init__(self) -> None:
        super().__init__()
        self.cart: list[dict[str, JsonValue]] = []
        self.requests_made: list[list[dict[str, JsonValue]]] = []
        self.fail_add_at: int | None = None
        self.submit_status = 200
        self.submit_answer: JsonValue = {"request_number": "REQ0010009", "request_id": "r9"}
        self.cart_status: list[int] = []
        self.odd_shape = False
        self.slips_in: dict[str, JsonValue] | None = None
        self.loses_the_third = False
        self.arrives_with_the_form: dict[str, JsonValue] | None = None
        self.filled = asyncio.Event()  # Set once something is in the cart.

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith(CART) or path.endswith("/add_to_cart") or OTHER_ID in path:
            self.requests.append(request)
            return self._cart(request, path)
        return super().handler(request)

    def _cart(self, request: httpx.Request, path: str) -> httpx.Response:
        if path == f"{CATALOG}/{OTHER_ID}":
            other = {**SOFTWARE_ITEM, "sys_id": OTHER_ID, "name": "MacPorts"}
            if self.arrives_with_the_form:
                self.cart.append(self.arrives_with_the_form)
            return httpx.Response(200, json={"result": other})
        if path == CART:
            status = self.cart_status.pop(0) if self.cart_status else 200
            if status != 200:
                return httpx.Response(status, json={"error": {"message": "ACL"}})
            if self.odd_shape:
                return httpx.Response(200, json={"result": {"cart_id": "c1", "rows": [1]}})
            grouped = {"cart_id": "c1", "subtotal_price": "$0.00", "none": {"items": self.cart}}
            return httpx.Response(200, json={"result": grouped})
        if path == f"{CART}/submit_order":
            if self.submit_status != 200:
                return httpx.Response(self.submit_status, json={"error": {"message": "no"}})
            self.requests_made.append(self.cart)
            self.cart = []
            return httpx.Response(200, json={"result": self.submit_answer})
        if self.fail_add_at == len(self.cart):
            return httpx.Response(500, json={"error": {"message": "busy"}})
        item_id = path.split("/")[-2]
        name = "MacPorts" if item_id == OTHER_ID else "Visual Studio Code"
        self.cart.append(line(f"l{len(self.cart)}", item_id, name))
        self.filled.set()
        if self.slips_in:
            self.cart.append(self.slips_in)
            self.slips_in = None
        if self.loses_the_third and len(self.cart) == 3:
            self.cart.pop()
        return httpx.Response(200, json={"result": {"cart_id": "c1", "items": self.cart}})

    def posts(self) -> list[str]:
        return [r.url.path for r in self.requests if r.method == "POST"]


def line(sys_id: str, item_id: str, name: str) -> dict[str, JsonValue]:
    return {"cart_item_id": sys_id, "catalog_item_id": item_id, "item_name": name}


@pytest.fixture
def instance() -> CartServiceNow:
    return CartServiceNow()


async def order(
    instance: CartServiceNow, arguments: dict[str, object] = TWO, *, dry_run: bool = False
) -> dict[str, object]:
    result = await call(instance, "servicenow_order_items", arguments, dry_run=dry_run)
    assert isinstance(result, dict)
    return result


async def test_several_items_become_one_request(instance: CartServiceNow) -> None:
    result = await order(instance)
    assert result["sent"] is True
    assert result["number"] == "REQ0010009"
    assert result["url"] == f"{BASE}/sc_request.do?sys_id=r9"
    assert result["items"] == ["RITM0010009"]
    assert result["ordered"] == ["Visual Studio Code", "Visual Studio Code"]
    assert result["message"] == (
        "Requested 2 items as one request: Visual Studio Code; Visual Studio Code: REQ0010009."
    )
    add = f"{CATALOG}/{ITEM_ID}/add_to_cart"
    assert instance.posts() == [add, add, f"{CART}/submit_order"]
    assert len(instance.requests_made) == 1
    bodies = [json.loads(r.content) for r in instance.requests if r.method == "POST"]
    assert bodies[1] == {
        "sysparm_quantity": "2",
        "variables": {
            "justification": "Go work",
            "u_preferred_contact_phone_number": "555-0100",
            "platform": "mac",
        },
        "sysparm_no_validation": "true",
    }
    # The same form is read once, however many of the items use it.
    assert [r.url.path for r in instance.requests].count(f"{CATALOG}/{ITEM_ID}") == 1


async def test_different_items_go_in_one_request(instance: CartServiceNow) -> None:
    items = [{"item": ITEM_ID, "answers": RUFF}, {"item": OTHER_ID, "answers": RUFF}]
    result = await order(instance, {"items": items})
    assert result["ordered"] == ["Visual Studio Code", "MacPorts"]
    assert [[text(x, "item_name") for x in made] for made in instance.requests_made] == [
        ["Visual Studio Code", "MacPorts"]
    ]


async def test_a_dry_run_reads_the_cart_and_shows_every_request(instance: CartServiceNow) -> None:
    result = await order(instance, dry_run=True)
    assert result["sent"] is False
    assert str(result["message"]).startswith("DRY RUN")
    assert instance.posts() == []
    adds = result["cart_requests"]
    assert isinstance(adds, list)
    assert [a["path"] for a in adds] == [f"{CATALOG}/{ITEM_ID}/add_to_cart"] * 2
    assert result["request"] == {"method": "POST", "path": f"{CART}/submit_order", "body": {}}
    assert (result["number"], result["url"], result["items"]) == (None, None, [])


@pytest.mark.parametrize("dry_run", [True, False])
async def test_a_cart_that_already_holds_something_is_left_alone(
    instance: CartServiceNow, *, dry_run: bool
) -> None:
    instance.cart = [line("old", "a" * 32, "Desk chair")]
    with pytest.raises(ToolError, match=r"already holds: Desk chair\. .* nothing was added"):
        await order(instance, dry_run=dry_run)
    assert instance.posts() == []
    assert len(instance.cart) == 1


async def test_a_full_cart_is_reported_before_the_answers(instance: CartServiceNow) -> None:
    instance.cart = [line("old", "a" * 32, "Desk chair")]
    with pytest.raises(ToolError, match="already holds: Desk chair"):
        await order(instance, UNANSWERED, dry_run=True)
    assert [r.url.path for r in instance.requests] == [CART]


async def test_a_cart_filled_while_the_forms_are_read_is_left_alone(
    instance: CartServiceNow,
) -> None:
    instance.arrives_with_the_form = line("x", "a" * 32, "Desk chair")
    items = [{"item": OTHER_ID, "answers": RUFF}, {"item": OTHER_ID, "answers": GO}]
    with pytest.raises(ToolError, match="already holds: Desk chair"):
        await order(instance, {"items": items})
    assert instance.posts() == []


async def test_a_problem_several_items_share_is_told_once(instance: CartServiceNow) -> None:
    with pytest.raises(ToolError) as refused:
        await order(instance, UNANSWERED, dry_run=True)
    message = str(refused.value)
    assert "Items 1, 2 (Visual Studio Code): 'Visual Studio Code' requires answers to" in message
    assert message.count("requires answers to") == 1
    assert "servicenow_get_catalog_form" in message
    assert "Nothing was sent" not in message  # Said once, as "Nothing was put in the cart".


async def test_every_item_is_checked_before_anything_is_added(instance: CartServiceNow) -> None:
    items = [
        {"item": ITEM_ID, "answers": RUFF},
        {"item": ITEM_ID, "answers": {"platform": "amiga"}},
        {"item": OTHER_ID, "answers": {"platform": "mac"}},
    ]
    with pytest.raises(ToolError) as refused:
        await order(instance, {"items": items})
    message = str(refused.value)
    assert "Nothing was put in the cart" in message
    assert "Item 1" not in message
    assert "Item 2 (Visual Studio Code): " in message
    assert "Item 3 (MacPorts): 'MacPorts' requires answers to: justification" in message
    assert instance.posts() == []


async def test_a_form_that_is_not_ordered_cannot_go_in_the_cart(instance: CartServiceNow) -> None:
    instance.portal_page = portal_page({**PORTAL_ITEM, "sys_class_name": "sc_cat_item_producer"})
    items = [{"item": FORM_ID}, {"item": FORM_ID, "quantity": 2}]
    with pytest.raises(ToolError, match=r"Items 1, 2 \(.*\): .* servicenow_order_item"):
        await order(instance, {"items": items})
    assert instance.posts() == []


async def test_the_same_item_twice_is_refused(instance: CartServiceNow) -> None:
    items = [{"item": ITEM_ID, "answers": RUFF}, {"item": ITEM_ID, "answers": RUFF}]
    with pytest.raises(ToolError, match=r"Item 2 .* same as item 1.* quantity"):
        await order(instance, {"items": items})
    assert instance.posts() == []


async def test_a_misspelled_field_is_refused_rather_than_ignored(instance: CartServiceNow) -> None:
    items = [{"item": ITEM_ID, "answer": RUFF}, {"item": OTHER_ID, "answers": RUFF}]
    with pytest.raises(ToolError, match="answer"):
        await order(instance, {"items": items})
    assert instance.requests == []


async def test_a_failed_add_says_what_the_cart_may_hold(instance: CartServiceNow) -> None:
    instance.fail_add_at = 1
    with pytest.raises(ToolError) as failed:
        await order(instance)
    message = str(failed.value)
    assert "Item 2 (Visual Studio Code) could not be put in the cart" in message
    assert "HTTP 500" in message
    assert "Nothing was ordered" in message
    assert f"{CART}/submit_order" not in instance.posts()


async def test_something_added_meanwhile_stops_the_order(instance: CartServiceNow) -> None:
    instance.slips_in = line("x", "a" * 32, "Desk chair")
    with pytest.raises(ToolError, match=r"Desk chair.*not submitted.*Nothing was ordered"):
        await order(instance)
    assert f"{CART}/submit_order" not in instance.posts()


async def test_the_right_count_of_the_wrong_items_stops_the_order(instance: CartServiceNow) -> None:
    instance.slips_in = line("x", "a" * 32, "Desk chair")
    instance.loses_the_third = True
    with pytest.raises(ToolError, match="not submitted"):
        await order(instance)
    assert instance.requests_made == []


async def test_a_cart_it_cannot_read_is_never_submitted(instance: CartServiceNow) -> None:
    instance.odd_shape = True
    with pytest.raises(ToolError, match=r"no items this tool recognizes .*cart_id, rows"):
        await order(instance)
    assert f"{CART}/submit_order" not in instance.posts()


async def test_a_cart_that_fails_to_read_back_is_never_submitted(instance: CartServiceNow) -> None:
    instance.cart_status = [200, 200, 403]
    with pytest.raises(ToolError, match=r"could not be read back: You do not have permission"):
        await order(instance)
    assert f"{CART}/submit_order" not in instance.posts()


async def test_a_failed_submit_says_to_check_before_trying_again(instance: CartServiceNow) -> None:
    instance.submit_status = 500
    with pytest.raises(ToolError) as failed:
        await order(instance)
    message = str(failed.value)
    assert "submitting the cart failed: ServiceNow returned HTTP 500" in message
    assert "servicenow_list_requests" in message
    with pytest.raises(ToolError, match="already holds"):
        await order(instance)


async def test_an_answer_without_a_number_is_not_called_ordered(instance: CartServiceNow) -> None:
    instance.submit_answer = {"cart_id": "c1"}
    result = await order(instance)
    assert (result["sent"], result["number"], result["url"]) == (True, None, None)
    assert "gave no request number" in str(result["message"])
    assert "servicenow_list_requests" in str(result["message"])


@pytest.fixture
def slow_cart(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make reading the cart take long enough for another order to get in between."""
    read_cart = ServiceNow.cart

    async def slowly(self: ServiceNow) -> JsonValue:
        answer = await read_cart(self)
        await asyncio.sleep(0.01)
        return answer

    monkeypatch.setattr(ServiceNow, "cart", slowly)


@pytest.mark.usefixtures("slow_cart")
async def test_a_repeat_during_an_order_waits_for_it(instance: CartServiceNow) -> None:
    async with make_api(instance, dry_run=False) as api:
        server = build_server(servicenow_settings(), {"servicenow": Connected(api, "x")})
        first = asyncio.create_task(server.call_tool("servicenow_order_items", TWO))
        await instance.filled.wait()
        repeat = await server.call_tool("servicenow_order_items", TWO)
        await first
    # Not "the cart already holds ...": what it holds is the first call's own order.
    assert isinstance(repeat, CallToolResult)
    assert repeat.structured_content is not None
    assert repeat.structured_content["repeat_suppressed"] is True
    assert len(instance.requests_made) == 1


@pytest.mark.usefixtures("slow_cart")
async def test_identical_and_overlapping_orders(instance: CartServiceNow) -> None:
    other = {"items": [{"item": OTHER_ID, "answers": RUFF}, {"item": OTHER_ID, "answers": GO}]}
    async with make_api(instance, dry_run=False) as api:
        server = build_server(servicenow_settings(), {"servicenow": Connected(api, "x")})
        await asyncio.gather(
            server.call_tool("servicenow_order_items", TWO),
            server.call_tool("servicenow_order_items", TWO),
            server.call_tool("servicenow_order_items", other),
        )
    # The repeat was sent once, and the two orders did not share a cart.
    assert [{text(x, "item_name") for x in made} for made in instance.requests_made] == [
        {"Visual Studio Code"},
        {"MacPorts"},
    ]


def test_cart_lines_are_found_wherever_they_sit_once_each() -> None:
    one = line("l1", ITEM_ID, "One")
    answer: JsonValue = {
        "result": {
            "items": [one],
            "none": {"items": [one]},
            "monthly": {"items": [{"cart_item_id": "l2", "name": "Two"}, {"cart_item_id": ""}]},
        }
    }
    assert cart_lines(answer) == [CartLine("l1", ITEM_ID, "One"), CartLine("l2", "", "Two")]
    assert cart_lines({"result": {"cart_id": "c1"}}) == []
    assert cart_lines(None) == []
