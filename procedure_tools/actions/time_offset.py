"""
Sandbox virtual clock of the tender (time_offset, enabled with --time-offset or env TIME_OFFSET).

The waiting actions (tender_wait_next_check, tender_wait_status, tender_wait_auction, wait_date,
tender_awards_wait_complaint_period, tender_cancellation_wait_status) move the tender clock forward
(POST tenders/{id}/time_offset) instead of waiting for the tender dates; the API, the chronograph and the auction
module work in the tender clock. The tender clock offset is in the tender procurementMethodDetails
(time_offset=<seconds>), the templates use it for "now" (from_now_iso) and for the real server dates
(to_tender_clock).

--time-offset-initial (env TIME_OFFSET_INITIAL) creates the tender (framework) in a clock with this offset,
a negative one starts it in the past. A tender of an agreement isn't given it: it gets the clock of the agreement
(its time_offset can't be less than the agreement one).
"""

import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any

import requests

from procedure_tools.actions.common import refresh_tender, sleep, tender_id, tender_token
from procedure_tools.context import Context
from procedure_tools.steps import Step
from procedure_tools.utils.data import SECONDS_BUFFER, get_data
from procedure_tools.utils.date import fix_datetime, get_utcnow, parse_date
from procedure_tools.utils.handlers import tender_time_offset_success_handler
from procedure_tools.utils.helpers import get_time_offset, set_details_time_offset
from procedure_tools.utils.runtime import get_controller

logger = logging.getLogger(__name__)

# the auction module plans an auction only when its start is in the future (in real time):
# the clock is moved to a bit before the auction start, so the auction module has time to replan it
AUCTION_START_BUFFER = timedelta(minutes=2)
# an auction that isn't run by the auction module this long after its start is replanned (see get_stuck_auctions)
AUCTION_STUCK_DELAY = timedelta(minutes=1)
# the auction module stage of an auction it hasn't run in time (its chronograph was late): it waits to be replanned
AUCTION_RESCHEDULED_STAGE = -101
AUCTION_API_TIMEOUT = 10


# "agreement": {...} or "agreements": [...] of a tender data file (not "agreementDuration" and alike)
AGREEMENT_KEY_RE = re.compile(r'"agreements?"\s*:')


def time_offset_enabled(context: Context) -> bool:
    return bool(context.get("time_offset"))


def is_agreement_step(step: Step) -> bool:
    """Whether the step creates a tender of an agreement (it has the agreement clock)."""
    if step.data is not None:
        content = json.dumps(step.data)
    elif step.path:
        with open(step.path, encoding="utf-8") as file:
            content = file.read()
    else:
        return False
    return bool(AGREEMENT_KEY_RE.search(content))


def load_in_initial_clock(context: Context, step: Step, details_field: str) -> dict[str, Any]:
    """
    Data of a step that creates a tender (details_field="procurementMethodDetails") or a framework
    (details_field="frameworkDetails"): with --time-offset-initial it's rendered in that clock
    and the details field gets time_offset=<seconds>.
    """
    seconds = context.get("time_offset_initial")
    if not seconds or is_agreement_step(step):
        return context.load(step)
    with context.clock(timedelta(seconds=seconds)):
        data = context.load(step)
    obj = data.setdefault("data", {})
    obj[details_field] = set_details_time_offset(obj.get(details_field), seconds)
    logger.info(f"Created in the clock with time_offset={seconds} (--time-offset-initial)\n")
    return data


def get_tender_clock(context: Context) -> dict[str, Any]:
    """The tender clock: {"time_offset": <seconds>, "now": "<the tender now>"}."""
    response = context.client.get(f"tenders/{tender_id(context)}/time_offset")
    return get_data(response)


def move_tender_clock(context: Context, now: str | datetime, date_info_str: str | None = None) -> bool:
    """
    Move the tender clock forward to ``now`` (a date in the tender clock), the tender in context is refreshed;
    a date the tender clock has already passed is skipped. Returns whether the clock is moved.
    """
    target = parse_date(now) if isinstance(now, str) else now
    info_str = f" for {date_info_str}" if date_info_str else ""
    current = parse_date(get_tender_clock(context)["now"])
    if target <= current:
        logger.info(f"The tender clock is already at {current.isoformat()}{info_str}, not moved\n")
        return False
    logger.info(f"Moving the tender clock to {target.isoformat()}{info_str}...\n")
    controller = get_controller()
    if controller:
        controller.set_activity(None, "moving the tender clock")
    context.client.post(
        f"tenders/{tender_id(context)}/time_offset",
        json={"data": {"now": target.isoformat()}},
        acc_token=tender_token(context),
        auth_token=context.args.token,
        success_handler=tender_time_offset_success_handler,
    )
    refresh_tender(context)
    return True


def is_in_future(context: Context, date: str) -> bool:
    """Whether a real date of the server (e.g. next_check) is still ahead."""
    now = fix_datetime(get_utcnow(), context.get("client_timedelta") or timedelta())
    return parse_date(date) > now


def move_tender_clock_to_next_check(context: Context, next_check: str) -> bool:
    """next_check is in the real time (the chronograph works in it), the clock is moved to it in the tender clock."""
    time_offset = timedelta(seconds=get_tender_clock(context)["time_offset"])
    return move_tender_clock(context, parse_date(next_check) + time_offset, "the next chronograph check")


def get_pending_auctions(tender: dict[str, Any]) -> list[tuple[datetime, str | None]]:
    """
    The auctions that are not finished yet (of the active lots, or of the tender):
    (start date, the auction url - set when the auction module has planned the auction).
    """
    if tender.get("lots"):
        objs = [lot for lot in tender["lots"] if lot.get("status", "active") == "active"]
    else:
        objs = [tender]
    return [
        (parse_date(obj["auctionPeriod"]["startDate"]), obj.get("auctionUrl"))
        for obj in objs
        if (obj.get("auctionPeriod") or {}).get("startDate") and not obj["auctionPeriod"].get("endDate")
    ]


def get_auction_stage(auction_url: str) -> int | None:
    """
    The current stage of an auction in the auction module (its api: /api/auctions/<id> on the auction url host),
    None if it isn't known.
    """
    api_url = auction_url.replace("/tenders/", "/api/auctions/", 1)
    try:
        response = requests.get(api_url, timeout=AUCTION_API_TIMEOUT)
        response.raise_for_status()
        stage = response.json().get("current_stage")
    except (requests.RequestException, ValueError) as e:
        logger.info(f"The auction module state of {auction_url} isn't known: {e}\n")
        return None
    return stage if isinstance(stage, int) else None


def get_stuck_auctions(auctions: list[tuple[datetime, str | None]], now: datetime) -> list[datetime]:
    """
    The auctions the auction module won't run without being replanned by the API, their start has passed:
    - not planned (no auction url): the auction module skips an auction whose start has passed when it gets the tender
    - planned, but not run in time (AUCTION_RESCHEDULED_STAGE): e.g. its chronograph was busy with other auctions
    """
    return [
        start
        for start, auction_url in auctions
        if start < now - AUCTION_STUCK_DELAY
        and (not auction_url or get_auction_stage(auction_url) == AUCTION_RESCHEDULED_STAGE)
    ]


def get_tender_now(context: Context, tender: dict[str, Any]) -> datetime:
    """The tender "now": the real time of the server + the tender time offset."""
    real_now = fix_datetime(get_utcnow(), context.get("client_timedelta") or timedelta())
    return real_now + get_time_offset(tender)


def move_tender_clock_through_auctions(context: Context) -> None:
    """
    Move the tender clock to the start of every auction (one by one) while the tender is in active.auction.

    An auction the auction module won't run (see get_stuck_auctions) is replanned by the API at the next chronograph
    check (the auction "not finished in time"), so the clock is moved to it.
    """
    moved_to: datetime | None = None
    while True:
        tender = get_data(refresh_tender(context))
        if tender["status"] != "active.auction":
            return
        auctions = get_pending_auctions(tender)
        now = get_tender_now(context, tender)
        if auctions:
            target = min(start for start, _ in auctions) - AUCTION_START_BUFFER
            next_check = tender.get("next_check")
            if target > now and target != moved_to:
                # once per auction: the auction runs in real time, the clock is moved only to the next one
                move_tender_clock(context, target, "the auction start")
                moved_to = target
            elif next_check and is_in_future(context, next_check) and get_stuck_auctions(auctions, now):
                logger.info("The auction start has passed and the auction module hasn't run it, replanning...\n")
                move_tender_clock_to_next_check(context, next_check)
        controller = get_controller()
        if controller:
            controller.set_activity(None, "waiting for the auction")
        sleep(SECONDS_BUFFER)
