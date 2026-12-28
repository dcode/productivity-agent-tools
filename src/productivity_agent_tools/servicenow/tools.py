"""MCP tool definitions for ServiceNow: status, incidents, and requests from the catalog."""

import asyncio
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from productivity_agent_tools.errors import AgentToolsError
from productivity_agent_tools.payload import JsonObject, text
from productivity_agent_tools.products import ToolContext
from productivity_agent_tools.repeats import RepeatGuard
from productivity_agent_tools.servicenow.cart import (
    CheckedOrder,
    order_together,
    require_empty_cart,
)
from productivity_agent_tools.servicenow.client import ServiceNow
from productivity_agent_tools.servicenow.forms import CatalogForm
from productivity_agent_tools.servicenow.journal import parse_journal
from productivity_agent_tools.servicenow.models import (
    CatalogItem,
    CatalogSearch,
    FieldValue,
    FormQuestion,
    FormScript,
    FormView,
    Incident,
    IncidentSummary,
    IncidentWriteResult,
    ItemToOrder,
    OrderItemsWriteResult,
    OrderWriteResult,
    QuestionChoice,
    RequestItem,
    RequestItemSummary,
    ServiceNowStatus,
)
from productivity_agent_tools.tooling import READ, WRITE, anticipated
from productivity_agent_tools.writes import WriteRequest, once, report


def _summary(servicenow: ServiceNow, row: JsonObject) -> IncidentSummary:
    """Read the fields every incident model has from a record with display values.

    Args:
        servicenow: The client, for the record's address.
        row: The record.

    Returns:
        The summary.
    """
    sys_id = _stored(row, "sys_id")
    return IncidentSummary(
        number=_shown(row, "number") or "",
        short_description=_blank_to_none(row, "short_description"),
        state=_blank_to_none(row, "state"),
        priority=_blank_to_none(row, "priority"),
        opened_at=_blank_to_none(row, "opened_at"),
        updated_at=_blank_to_none(row, "sys_updated_on"),
        url=servicenow.record_url("incident", sys_id) if sys_id else None,
    )


def _shown(row: JsonObject, key: str) -> str | None:
    """Read a field as the form shows it, whether it came as text or in both forms.

    Args:
        row: The record, read with ``sysparm_display_value`` ``true`` or ``all``.
        key: Field name.

    Returns:
        The display value, or None when the field is missing.
    """
    return text(row, key) if not isinstance(row.get(key), dict) else text(row, key, "display_value")


def _stored(row: JsonObject, key: str) -> str | None:
    """Read a field's stored value (a reference's sys_id), whichever form it came in.

    Args:
        row: The record.
        key: Field name.

    Returns:
        The stored value, or None when the field is missing.
    """
    return text(row, key) if not isinstance(row.get(key), dict) else text(row, key, "value")


def _blank_to_none(row: JsonObject, key: str) -> str | None:
    """Read a field's display value, treating ServiceNow's empty string as absent.

    Args:
        row: The record.
        key: Field name.

    Returns:
        The value, or None when it is missing or empty.
    """
    return _shown(row, key) or None


async def _form_view(
    servicenow: ServiceNow, form: CatalogForm, defaults: dict[str, str]
) -> FormView:
    """Describe a form for the agent: its questions as the defaults leave them, and its rules.

    Args:
        servicenow: The client, for looking up names given for lookup questions.
        form: The form.
        defaults: Configured default answers by question name or label.

    Returns:
        The view.
    """
    resolved = await servicenow.with_lookups(form, defaults)
    configured, problems = form.configured_each(resolved)
    states = form.states(form.values(configured))
    return FormView(
        name=form.name,
        source=form.source,
        problems=problems,
        rules=[rule.describe() for rule in form.rules],
        description=form.description or None,
        questions=[
            FormQuestion(
                name=question.name,
                label=question.label,
                kind=question.kind,
                shown=states[question.name].visible,
                required=states[question.name].mandatory,
                choices=[
                    QuestionChoice(value=choice.value, label=choice.label)
                    for choice in question.choices
                ],
                default=configured.get(question.name) or question.default or None,
                help_text=question.help_text or None,
                lookup_table=question.lookup_table or None,
            )
            for question in form.questions
        ],
        scripts=[
            FormScript(when=script.when, field=script.field or None, code=script.code)
            for script in form.scripts
        ],
    )


def _on_form(form: CatalogForm, defaults: dict[str, str]) -> dict[str, str]:
    """Keep the shared order defaults that name a question this item's form has.

    Args:
        form: The item's form.
        defaults: ``[servicenow.order_defaults]``.

    Returns:
        The defaults that apply to this form.
    """
    return {key: answer for key, answer in defaults.items() if form.find(key) is not None}


async def _order_variables(
    servicenow: ServiceNow, form: CatalogForm, answers: dict[str, str]
) -> dict[str, str]:
    """Check an order's answers against the item's form, shared defaults included.

    Args:
        servicenow: The client, for looking up names given for lookup questions.
        form: The item's form.
        answers: Answers by question name or label.

    Returns:
        The values to send, by variable name.

    Raises:
        AgentToolsError: If the form would not take the answers.
    """
    defaults = _on_form(form, servicenow.settings.order_defaults)
    return form.answers(
        await servicenow.with_lookups(form, answers),
        await servicenow.with_lookups(form, defaults),
    )


async def _checked_orders(servicenow: ServiceNow, items: list[ItemToOrder]) -> list[CheckedOrder]:
    """Check every item of an order for several, reading each form once.

    Args:
        servicenow: The client.
        items: The items as given.

    Returns:
        The items, ready to order.

    Raises:
        AgentToolsError: If any cannot be ordered this way; the message covers them all.
    """
    names = dict.fromkeys(wanted.item for wanted in items)
    forms = {name: await servicenow.catalog_form(name) for name in names}
    orders: list[CheckedOrder] = []
    # Which items have each problem: a form used for many items has the same one many times.
    problems: dict[tuple[str, str], list[int]] = {}
    for position, wanted in enumerate(items, start=1):
        form = forms[wanted.item]
        problem = None
        if form.is_producer:
            problem = (
                "this form creates another kind of record, so it cannot go in the cart; "
                "submit it on its own with servicenow_order_item."
            )
        else:
            try:
                variables = await _order_variables(servicenow, form, wanted.answers)
            except AgentToolsError as exc:
                problem = str(exc).removesuffix(" Nothing was sent.")
            else:
                order = CheckedOrder(form, variables, wanted.quantity)
                if order in orders:
                    problem = (
                        f"the same as item {orders.index(order) + 1}, answers included; use "
                        "quantity to order more than one."
                    )
                orders.append(order)
        if problem:
            problems.setdefault((form.name, problem), []).append(position)
    if problems:
        told = [
            f"Item{'s' if len(at) > 1 else ''} {', '.join(map(str, at))} ({name}): {problem}"
            for (name, problem), at in problems.items()
        ]
        raise AgentToolsError("Nothing was put in the cart. " + " ".join(told))
    return orders


def _request_item_summary(servicenow: ServiceNow, row: JsonObject) -> RequestItemSummary:
    """Read the fields every request-item model has, from a record with display values.

    Args:
        servicenow: The client, for the record's address.
        row: The record.

    Returns:
        The summary.
    """
    sys_id = _stored(row, "sys_id")
    return RequestItemSummary(
        number=_shown(row, "number") or "",
        item=_blank_to_none(row, "cat_item"),
        short_description=_blank_to_none(row, "short_description"),
        request=_blank_to_none(row, "request"),
        stage=_blank_to_none(row, "stage"),
        state=_blank_to_none(row, "state"),
        approval=_blank_to_none(row, "approval"),
        estimated_delivery=_blank_to_none(row, "estimated_delivery"),
        opened_at=_blank_to_none(row, "opened_at"),
        updated_at=_blank_to_none(row, "sys_updated_on"),
        url=servicenow.record_url("sc_req_item", sys_id) if sys_id else None,
    )


def register_servicenow_tools(
    server: MCPServer,
    servicenow: ServiceNow,
    context: ToolContext,
    repeats: RepeatGuard[IncidentWriteResult] | None = None,
) -> None:
    """Add the ServiceNow tools to a server.

    Args:
        server: The MCP server to add tools to.
        servicenow: ServiceNow client the tools call.
        context: Dry-run and session source for the status tool.
        repeats: Guard against identical repeated writes; a default one is made when None.
    """
    guard = repeats if repeats is not None else RepeatGuard[IncidentWriteResult]()
    orders = RepeatGuard[OrderWriteResult]()
    cart_orders = RepeatGuard[OrderItemsWriteResult]()
    # The user has one cart, so two orders through it must take turns.
    cart_in_use = asyncio.Lock()

    @server.tool(annotations=READ)
    @anticipated
    async def servicenow_status() -> ServiceNowStatus:
        """Check the ServiceNow connection: who is signed in, when they signed in, and dry-run.

        Call this first if another servicenow_ tool fails, to see what is wrong. If
        the browser session has expired, only the user can fix that: ask them to
        run 'productivity-agent-tools login servicenow'.
        """
        me = await servicenow.me()
        return ServiceNowStatus(
            base_url=servicenow.base_url,
            session_source=await context.current_source(),
            username=text(me, "user_name"),
            display_name=text(me, "name"),
            dry_run=context.dry_run,
        )

    @server.tool(annotations=READ)
    @anticipated
    async def servicenow_list_incidents(
        include_closed: bool = False,
        max_results: Annotated[int, Field(ge=1, le=100)] = 20,
    ) -> list[IncidentSummary]:
        """List the user's own incidents (tickets they raised or are the caller of), newest first.

        Check this before servicenow_create_incident, so the same problem is not
        reported twice.

        Args:
            include_closed: Also list resolved, closed and canceled incidents.
            max_results: Most incidents to return.
        """
        rows = await servicenow.my_incidents(include_closed=include_closed, max_results=max_results)
        return [_summary(servicenow, row) for row in rows]

    @server.tool(annotations=READ)
    @anticipated
    async def servicenow_get_incident(
        number: str, extra_fields: list[str] | None = None
    ) -> Incident:
        """Read one incident in detail: state, who is working on it, comments and resolution.

        extra_fields reads more fields by column name (such as u_site), each with its
        stored value and the text shown for it. For a field picked from a table, the
        stored value is the picked record's sys_id, which is what the incident form
        takes as the answer to that question.

        Args:
            number: Incident number, such as INC0012345.
            extra_fields: More fields to read, by column name.
        """
        extras = tuple(name.strip() for name in extra_fields or [] if name.strip())
        row = await servicenow.incident(number, extras)
        return Incident(
            **_summary(servicenow, row).model_dump(),
            description=_blank_to_none(row, "description"),
            urgency=_blank_to_none(row, "urgency"),
            impact=_blank_to_none(row, "impact"),
            category=_blank_to_none(row, "category"),
            assignment_group=_blank_to_none(row, "assignment_group"),
            assigned_to=_blank_to_none(row, "assigned_to"),
            resolved_at=_blank_to_none(row, "resolved_at"),
            close_notes=_blank_to_none(row, "close_notes"),
            comments=parse_journal(_shown(row, "comments") or ""),
            extra_fields={
                name: FieldValue(value=_stored(row, name), display=_shown(row, name))
                for name in extras
            },
        )

    @server.tool(annotations=READ)
    @anticipated
    async def servicenow_get_incident_form() -> FormView:
        """Show the helpdesk's incident form: its questions, what is required, the choices.

        Call this before servicenow_create_incident and answer its questions from
        what the user has said. A question with a default (set by the user in the
        config, or by the form) need not be answered. Ask the user for any required
        answer you do not know; never invent a phone number or a site. The form's
        rules show, hide and require questions as answers change (such as a
        subcategory only for one category): shown and required here are for the
        configured defaults alone, so read rules and ask about a question only
        once the answers that bring it up are known. A question
        with a lookup_table takes a record's sys_id; a name is looked up in that
        table, and used if exactly one record has it.
        """
        form = await servicenow.catalog_form(servicenow.settings.incident_form)
        return await _form_view(servicenow, form, servicenow.settings.incident_defaults)

    @server.tool(annotations=WRITE)
    @anticipated
    async def servicenow_create_incident(answers: dict[str, str]) -> IncidentWriteResult:
        """Open a helpdesk incident (a ticket) by submitting the "Create an incident" form.

        The helpdesk staff see it and act on it: check servicenow_list_incidents
        for one already open about the same problem, and confirm the answers with
        the user first. The form is submitted as the portal would, so the user is
        the caller and the helpdesk's own rules fill the incident from it.

        Answers are checked against the form before anything is sent: every
        required question must be answered (or have a default), and a choice must
        be one the form offers, given by its label or value in any case. If not,
        the error says what is missing or what the choices are, and nothing is sent.

        In dry-run mode nothing is sent and the result shows the request that
        would have been made. An identical create within 30 seconds is not sent again.

        Args:
            answers: Answers by question name or label, as servicenow_get_incident_form
                lists them, such as {"Category": "Software", "Please describe your issue
                below": "..."}. An empty answer clears a default.
        """
        form = await servicenow.catalog_form(servicenow.settings.incident_form)
        variables = form.answers(
            await servicenow.with_lookups(form, answers),
            await servicenow.with_lookups(form, servicenow.settings.incident_defaults),
        )

        async def send() -> IncidentWriteResult:
            outcome = await servicenow.submit_form(form, variables)
            number = text(outcome.response, "result", "number")
            sys_id = text(outcome.response, "result", "sys_id")
            table = text(outcome.response, "result", "table") or "incident"
            done = f"Opened incident {number}." if number else "Submitted the incident form."
            return IncidentWriteResult.model_validate(
                {
                    **report("create_incident", "ServiceNow", outcome, done),
                    "number": number,
                    "sys_id": sys_id,
                    "url": servicenow.record_url(table, sys_id) if sys_id else None,
                }
            )

        return await once(guard, ("create_incident", form.sys_id, tuple(variables.items())), send)

    @server.tool(annotations=READ)
    @anticipated
    async def servicenow_search_catalog(
        query: str, max_results: Annotated[int, Field(ge=1, le=50)] = 10
    ) -> CatalogSearch:
        """Search the service catalog, such as for software to request.

        Search by what the user wants (a program's name, "license", "laptop"). Show
        the user what was found and agree which item before reading its form.

        When nothing found fits (the program is not listed), use unlisted_item if
        the result names one: the helpdesk's form for requesting anything the
        catalog does not list, such as unlisted software. Pass it to
        servicenow_get_catalog_form and servicenow_order_item as the item.

        Args:
            query: Words to look for.
            max_results: Most items to return.
        """
        rows = await servicenow.search_catalog(query, max_results)
        items = [
            CatalogItem(
                sys_id=sys_id,
                name=text(row, "name") or sys_id,
                description=_blank_to_none(row, "short_description"),
                category=text(row, "category", "title") or _blank_to_none(row, "category"),
                ordered="producer"
                not in (text(row, "sys_class_name") or text(row, "type") or "").casefold(),
            )
            for row in rows
            if (sys_id := text(row, "sys_id"))
        ]
        return CatalogSearch(items=items, unlisted_item=servicenow.settings.unlisted_item)

    @server.tool(annotations=READ)
    @anticipated
    async def servicenow_get_catalog_form(item: str) -> FormView:
        """Show a catalog item's form: its questions, what is required, the choices, its rules.

        Call this before servicenow_order_item and answer its questions from what
        the user has said, asking for any required answer you do not know (such as
        a justification or a cost code); never invent one. Defaults from the
        user's [servicenow.order_defaults] fill questions the form has. The rules
        show, hide and require questions as answers change. Read the form's scripts
        too: they can require or hide more, or refuse a combination (such as a
        platform the item does not support), and the tool does not run them.

        Args:
            item: The item's sys_id (from servicenow_search_catalog) or its exact name.
        """
        form = await servicenow.catalog_form(item)
        return await _form_view(
            servicenow, form, _on_form(form, servicenow.settings.order_defaults)
        )

    @server.tool(annotations=WRITE)
    @anticipated
    async def servicenow_order_item(
        item: str,
        answers: dict[str, str] | None = None,
        quantity: Annotated[int, Field(ge=1, le=100)] = 1,
    ) -> OrderWriteResult:
        """Request one catalog item, such as software, as the portal's "Order now" does.

        For several items in one request, use servicenow_order_items instead.

        A request goes to approvers and fulfilment staff: check
        servicenow_list_requests for one already open for the same thing, and
        confirm the item and the answers with the user first. The request is for
        the user.

        Answers are checked against the item's form, rules included, before
        anything is sent, as servicenow_create_incident does. A form that creates
        another kind of record (not a request) is submitted instead of ordered.

        In dry-run mode nothing is sent and the result shows the request that
        would have been made. An identical order within 30 seconds is not sent again.

        Args:
            item: The item's sys_id (from servicenow_search_catalog) or its exact name.
            answers: Answers by question name or label, as servicenow_get_catalog_form
                lists them. An empty answer clears a default.
            quantity: How many, for items that take a quantity.
        """
        form = await servicenow.catalog_form(item)
        variables = await _order_variables(servicenow, form, answers or {})

        async def send() -> OrderWriteResult:
            if form.is_producer:
                outcome = await servicenow.submit_form(form, variables)
            else:
                outcome = await servicenow.order_form(form, variables, quantity)
            result = outcome.response
            number = text(result, "result", "request_number") or text(result, "result", "number")
            sys_id = text(result, "result", "request_id") or text(result, "result", "sys_id")
            table = text(result, "result", "table") or (
                "incident" if form.is_producer else "sc_request"
            )
            items = (
                await servicenow.items_of_request(sys_id)
                if outcome.sent and sys_id and not form.is_producer
                else []
            )
            what = "Submitted" if form.is_producer else "Requested"
            done = f"{what} {form.name}" + (f": {number}." if number else ".")
            return OrderWriteResult.model_validate(
                {
                    **report("order_item", "ServiceNow", outcome, done),
                    "item": form.name,
                    "number": number,
                    "sys_id": sys_id,
                    "url": servicenow.record_url(table, sys_id) if sys_id else None,
                    "items": items,
                }
            )

        key = ("order_item", form.sys_id, quantity, tuple(variables.items()))
        return await once(orders, key, send)

    @server.tool(annotations=WRITE)
    @anticipated
    async def servicenow_order_items(
        items: Annotated[list[ItemToOrder], Field(min_length=2, max_length=20)],
    ) -> OrderItemsWriteResult:
        """Request several catalog items as ONE request, through the user's shopping cart.

        Use this when the user wants things requested together, such as several
        programs: one request (REQ) with an item (RITM) for each. The same form can
        appear more than once with different answers, such as a software request form
        filled in for each program. Read each form with servicenow_get_catalog_form,
        check servicenow_list_requests, and confirm every item and its answers with
        the user first.

        Every item is checked against its form before anything is sent. The cart is
        the one the user sees in the portal, so it must be empty to start with; it is
        submitted only if it then holds exactly these items. If a step fails, the
        message says what may be left in the cart: tell the user, and do not order
        the items again until they have looked.

        In dry-run mode nothing is put in the cart, and the result shows the requests
        that would have been made. An identical order within 30 seconds is not sent
        again.

        Args:
            items: The items, each with its own answers and quantity.
        """
        # Before the answers, which are more work to put right. It waits its turn, so an
        # order under way does not make its own repeat find a full cart.
        async with cart_in_use:
            await require_empty_cart(servicenow)
        wanted = await _checked_orders(servicenow, items)
        names = [order.form.name for order in wanted]

        async def send() -> OrderItemsWriteResult:
            async with cart_in_use:
                outcome = await order_together(servicenow, wanted)
            result = outcome.submitted.response
            number = text(result, "result", "request_number") or text(result, "result", "number")
            sys_id = text(result, "result", "request_id") or text(result, "result", "sys_id")
            done = (
                f"Requested {len(names)} items as one request: {'; '.join(names)}: {number}."
                if number
                else "The cart was submitted, but ServiceNow gave no request number, so it may "
                "not have been ordered. Look for a new request with servicenow_list_requests. "
                "If there is none, the user can finish the order in the portal's cart."
            )
            return OrderItemsWriteResult.model_validate(
                {
                    **report("order_items", "ServiceNow", outcome.submitted, done),
                    "ordered": names,
                    "cart_requests": [
                        WriteRequest(method=add.method, path=add.path, body=add.payload)
                        for add in outcome.added
                    ],
                    "number": number,
                    "sys_id": sys_id,
                    "url": servicenow.record_url("sc_request", sys_id) if sys_id else None,
                    "items": await servicenow.items_of_request(sys_id) if sys_id else [],
                }
            )

        key = tuple((o.form.sys_id, o.quantity, tuple(o.variables.items())) for o in wanted)
        return await once(cart_orders, key, send)

    @server.tool(annotations=READ)
    @anticipated
    async def servicenow_list_requests(
        include_closed: bool = False,
        max_results: Annotated[int, Field(ge=1, le=100)] = 20,
    ) -> list[RequestItemSummary]:
        """List the user's requested items (RITM), newest first: stage, approval, delivery.

        Check this before servicenow_order_item, so the same thing is not
        requested twice.

        Args:
            include_closed: Also list closed, completed and canceled items.
            max_results: Most items to return.
        """
        rows = await servicenow.my_request_items(
            include_closed=include_closed, max_results=max_results
        )
        return [_request_item_summary(servicenow, row) for row in rows]

    @server.tool(annotations=READ)
    @anticipated
    async def servicenow_get_request_item(number: str) -> RequestItem:
        """Read one requested item in detail: stage, approval, who has it, comments.

        Args:
            number: The item's number, such as RITM0012345.
        """
        row = await servicenow.request_item(number)
        return RequestItem(
            **_request_item_summary(servicenow, row).model_dump(),
            quantity=_blank_to_none(row, "quantity"),
            requested_for=_blank_to_none(row, "requested_for"),
            due_date=_blank_to_none(row, "due_date"),
            closed_at=_blank_to_none(row, "closed_at"),
            close_notes=_blank_to_none(row, "close_notes"),
            assignment_group=_blank_to_none(row, "assignment_group"),
            assigned_to=_blank_to_none(row, "assigned_to"),
            comments=parse_journal(_shown(row, "comments") or ""),
        )
