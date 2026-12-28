"""Several catalog items ordered as one request, through the user's shopping cart.

The cart is the user's own, shared with the portal, and checking out orders
everything in it. So an order starts only from an empty cart, and the cart is
submitted only once it reads back as exactly the items just added. That second
check also proves the cart's answer was understood: one this module cannot read
looks empty, and an empty cart is not what was added. Nothing is ever removed
from the cart: whatever an interrupted order leaves there is the user's to order
or remove in the portal.
"""

from dataclasses import dataclass

from pydantic import JsonValue

from productivity_agent_tools.api import WriteOutcome
from productivity_agent_tools.errors import AgentToolsError
from productivity_agent_tools.payload import text, value
from productivity_agent_tools.servicenow.client import ServiceNow
from productivity_agent_tools.servicenow.forms import CatalogForm


@dataclass(frozen=True, slots=True)
class CheckedOrder:
    """One item to order, its answers already checked against its form.

    Attributes:
        form: The item's form.
        variables: Checked answers by variable name.
        quantity: How many.
    """

    form: CatalogForm
    variables: dict[str, str]
    quantity: int


@dataclass(frozen=True, slots=True)
class CartLine:
    """One line of the cart.

    Attributes:
        sys_id: The line's own ``sys_id``.
        item_id: The catalog item's ``sys_id``; empty when the answer does not state it.
        name: The catalog item's name.
    """

    sys_id: str
    item_id: str
    name: str


@dataclass(frozen=True, slots=True)
class CartOutcome:
    """What ordering through the cart sent, or would send.

    Attributes:
        added: One request per item, putting it in the cart.
        submitted: The request that orders the cart.
    """

    added: list[WriteOutcome]
    submitted: WriteOutcome


def cart_lines(answer: JsonValue) -> list[CartLine]:
    """Find the lines in the cart's answer, wherever they sit in it.

    The answer groups lines by how often they are billed, under keys that depend on
    the instance, so a line is known by its ``cart_item_id`` instead of its place.

    Args:
        answer: The decoded answer.

    Returns:
        The lines, each once; empty for an empty cart or an answer with no lines in it.
    """
    found: dict[str, CartLine] = {}
    waiting: list[JsonValue] = [answer]
    while waiting:
        current = waiting.pop(0)
        if isinstance(current, dict):
            if sys_id := text(current, "cart_item_id"):
                item_id = text(current, "catalog_item_id") or ""
                name = text(current, "item_name") or text(current, "name") or sys_id
                found.setdefault(sys_id, CartLine(sys_id, item_id, name))
            waiting.extend(current.values())
        elif isinstance(current, list):
            waiting.extend(current)
    return list(found.values())


async def require_empty_cart(servicenow: ServiceNow) -> None:
    """Refuse to go on when the user's cart holds something.

    Args:
        servicenow: The client.

    Raises:
        AgentToolsError: If it does, naming what it holds.
    """
    if held := cart_lines(await servicenow.cart()):
        raise AgentToolsError(
            f"The user's ServiceNow cart already holds: {_names(held)}. Submitting it would "
            "order that too, so nothing was added. Ask the user to order it or remove it in "
            "the portal's cart, then try again."
        )


async def order_together(servicenow: ServiceNow, orders: list[CheckedOrder]) -> CartOutcome:
    """Put items in the user's empty cart and submit it as one request.

    Args:
        servicenow: The client.
        orders: The items, checked.

    Returns:
        The requests sent; under dry-run, the ones that would be.

    Raises:
        AgentToolsError: If the cart is not empty to begin with, an item cannot be added,
            the cart does not read back as these items, or it cannot be submitted. The
            message says what may be left in the cart.
    """
    await require_empty_cart(servicenow)
    added: list[WriteOutcome] = []
    for position, order in enumerate(orders, start=1):
        try:
            added.append(await servicenow.add_to_cart(order.form, order.variables, order.quantity))
        except AgentToolsError as exc:
            raise AgentToolsError(
                f"Item {position} ({order.form.name}) could not be put in the cart: {exc} "
                "Nothing was ordered, but the user's cart may hold the items up to this one. "
                "Ask them to order or remove those in the portal's cart before trying again."
            ) from exc
    if all(outcome.sent for outcome in added):
        await _check_cart(servicenow, orders)
    try:
        submitted = await servicenow.submit_cart()
    except AgentToolsError as exc:
        raise AgentToolsError(
            f"The items are in the user's cart, but submitting the cart failed: {exc} It may "
            "have been ordered all the same: look for a new request with "
            "servicenow_list_requests before anything else. If there is none, the user can "
            "finish the order in the portal's cart. Do not order the items again."
        ) from exc
    return CartOutcome(added, submitted)


async def _check_cart(servicenow: ServiceNow, orders: list[CheckedOrder]) -> None:
    """Make sure the cart holds exactly the items just added, before it is submitted.

    Args:
        servicenow: The client.
        orders: The items added.

    Raises:
        AgentToolsError: If the cart cannot be read, or holds anything else.
    """
    try:
        answer = await servicenow.cart()
    except AgentToolsError as exc:
        seen = f"the cart could not be read back: {exc} It"
    else:
        lines = cart_lines(answer)
        item_ids = {order.form.sys_id for order in orders}
        names = {order.form.name for order in orders}
        if len(lines) == len(orders) and all(
            line.item_id in item_ids or (not line.item_id and line.name in names) for line in lines
        ):
            return
        if lines:
            seen = f"the cart holds {_names(lines)}, not just those items, so it"
        else:
            result = value(answer, "result")
            keys = ", ".join(result) if isinstance(result, dict) else type(result).__name__
            seen = f"the cart shows no items this tool recognizes (its answer has: {keys}), so it"
    raise AgentToolsError(
        f"{len(orders)} items were put in the user's cart, but {seen} was not submitted. "
        "Nothing was ordered. Ask the user to check the cart in the portal and finish the "
        "order there."
    )


def _names(lines: list[CartLine]) -> str:
    """List the names of cart lines.

    Args:
        lines: The lines.

    Returns:
        The names, separated by semicolons.
    """
    return "; ".join(line.name for line in lines)
