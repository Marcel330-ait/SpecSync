"""Queue public sourcing from narrowly recognized private pilot mail."""

# ruff: noqa: SIM905
# Keep the apparel vocabularies on compact, easily scanned lines.

import os
import re
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth import Actor
from ..models import AgentTask
from .business_models import ChannelMessage, WishRequest
from .public_sourcing import _AGENT_TASK_KEY, _RESULT_KEY, PUBLIC_AGENT_INPUT, Budget, ResearchRequest, _enqueue_agent

_QUOTE = re.compile(
    r"^(?:>|On .{0,500}wrote:|From:|Sent:|[- ]*Original Message[- ]*|在.{0,500}写道[：:]|--\s*$)", re.IGNORECASE
)
_STYLE = re.compile(
    r"(?:\b(?:sku|style\s+(?:code|number|no\.?))\s*[:：#]?\s*|(?:货号|款号)\s*[:：#]?\s*)"
    r"([A-Za-z0-9][A-Za-z0-9_-]{2,39})(?![\w-])",
    re.IGNORECASE,
)
_REQUEST = re.compile(
    r"(?:^\s*(?:product|item|garment|商品|品名|找款|款式)\s*[:：]\s*"
    r"|\b(?:source|looking for|look for|find|need|requesting|want to buy)\s+|(?:想找|寻找|求购|帮我找|找一款))",
    re.IGNORECASE,
)
_GARMENTS = set(
    "blazer blouse cardigan coat coats denim dress dresses hoodie hoodies jacket jackets jeans joggers leggings "
    "overalls parka pants polo polos pullover raincoat shirt shirts shorts skirt skirts sweater sweaters sweatshirt "
    "sweatshirts tee tees t-shirt t-shirts top tracksuit trousers vest waistcoat".split()
)
_DESCRIPTORS = set(
    "baby beige black blue brown camel canvas charcoal check checked corduroy cotton cream cropped double-breasted "
    "down durable embroidered faux fitted fleece floral girls gray green grey hooded ivory khaki knit knitted lace leather "
    "linen lined long long-sleeve loose men men's mens navy nylon olive orange oversized padded pink plaid polyester "
    "purple quarter-zip quilted red relaxed ribbed rib-knit satin short short-sleeve silk slim soft solid striped suede thermal unisex "
    "utility velvet water-resistant waterproof white wide wide-leg women women's womens wool woven yellow zip zip-up".split()
)
_CHINESE_GARMENTS = set(
    "风衣 大衣 夹克 外套 衬衫 裤子 牛仔裤 半身裙 裙子 连衣裙 卫衣 毛衣 西装 马甲 羽绒服 短裤 针织衫 背心 T恤".split()
)
_CHINESE_DESCRIPTORS = set(
    "短袖 长袖 男士 女士 儿童 黑色 白色 红色 米色 卡其色 蓝色 绿色 棕色 灰色 驼色 纯棉 全棉 亚麻 牛仔 羊毛 真丝 连帽 宽松 修身 印花 条纹 格纹 加绒".split()
)
_CHINESE_WORD = re.compile(
    "|".join(sorted(_CHINESE_GARMENTS | _CHINESE_DESCRIPTORS, key=lambda word: (-len(word), word)))
)
_WORD = re.compile(r"[A-Za-z]+(?:['’-][A-Za-z]+)*")
_CURRENCY = r"USD|CNY|RMB|EUR|GBP|CAD|AUD|JPY|HKD|SGD|CHF|INR|KRW|NZD|AED|MXN|BRL|SEK|DKK|NOK"
_AMOUNT = r"[1-9][0-9]{0,7}(?:\.[0-9]{1,4})?|0\.[0-9]{1,4}"
_PRICE = re.compile(
    rf"(?<![\w.,+\-])(?:(?P<first>{_CURRENCY})\s+(?P<price_first>{_AMOUNT})"
    rf"|(?P<price_last>{_AMOUNT})\s+(?P<last>{_CURRENCY}))(?![\w,.])",
    re.IGNORECASE,
)
_UNIT = re.compile(r"^\s*(?:/\s*(?:pc|piece|unit)\b|per\s+(?:pc|piece|unit)\b|/\s*件)", re.IGNORECASE)
_TARGET = re.compile(
    r"\b(?:budget|target|up to|maximum|max|at most|no more than|under)\b|预算|目标|上限|最多|不超过", re.IGNORECASE
)
_RANGE = re.compile(
    r"(?:\b(?:between|from)\s*$|[0-9]\s*[-–—~～/]\s*$|\s*(?:[-–—~～]|to\b|or\b|至)\s*[0-9])", re.IGNORECASE
)
_APPROX_DOLLARS = re.compile(rf"\b(?:about|around|approximately)\s+({_AMOUNT})\s*dollars\b", re.IGNORECASE)
_DOLLAR_TARGET = re.compile(r"\b(?:budget|target|price)\b", re.IGNORECASE)


def _fresh_text(body: str) -> list[str]:
    lines = []
    for line in body[:4000].splitlines():
        line = line.strip()
        if _QUOTE.match(line):
            break
        if line:
            lines.append(line)
    return lines


def _product_query(lines: list[str]) -> str | None:
    codes = {
        match.group(1).upper()
        for line in lines
        if "@" not in line and "://" not in line
        for match in _STYLE.finditer(line)
        if any(character.isdigit() for character in match.group(1))
    }
    if codes:
        return next(iter(codes)) if len(codes) == 1 else None
    terms = set()
    for line in lines:
        request = _REQUEST.search(line[:200])
        if not request or "@" in line or "://" in line:
            continue
        # Rebuild a public search phrase from apparel vocabulary, not arbitrary customer text.
        search_segment = line[request.end() : request.end() + 120]
        english = [word.lower().replace("’", "'") for word in _WORD.findall(search_segment)]
        chinese = _CHINESE_WORD.findall(search_segment)
        if _GARMENTS.intersection(english):
            terms.add(" ".join(dict.fromkeys(word for word in english if word in _GARMENTS or word in _DESCRIPTORS)))
        elif _CHINESE_GARMENTS.intersection(chinese):
            terms.add("".join(dict.fromkeys(chinese)))
    return next(iter(terms)) if len(terms) == 1 else None


def _budget(lines: list[str]) -> Budget | None:
    prices = [(line, match) for line in lines for match in _PRICE.finditer(line)]
    if len(prices) != 1:
        return None
    line, match = prices[0]
    before, after = line[: match.start()], line[match.end() :]
    unit = _UNIT.match(after)
    if _RANGE.search(before + after) or not (unit or "单价" in before):
        return None
    if not (_TARGET.search(before) or (not before.strip() and unit and not after[unit.end() :].strip(" .!。！"))):
        return None
    currency = (match["first"] or match["last"]).upper()
    amount = match["price_first"] or match["price_last"]
    if not Decimal(amount):
        return None
    return Budget(max_unit_price=amount, currency="CNY" if currency == "RMB" else currency)


def _approximate_dollars(lines: list[str]) -> Decimal | None:
    if any(_PRICE.search(line) for line in lines):
        return None
    matches = [(line, match) for line in lines for match in _APPROX_DOLLARS.finditer(line)]
    if len(matches) == 1:
        line, match = matches[0]
        if _DOLLAR_TARGET.search(line[: match.start()]) and (amount := Decimal(match[1])) > 0:
            return amount
    return None


def _inheritable_query(text: str) -> str | None:
    if not text.isprintable() or not re.fullmatch(r"[^.!?;:@。？！；：]{1,100}", text):
        return None
    english = {word.lower() for word in _WORD.findall(text)}
    if _GARMENTS.intersection(english) or _CHINESE_GARMENTS.intersection(_CHINESE_WORD.findall(text)):
        return ResearchRequest(query=text).query
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{2,39}", text) and any(char.isdigit() for char in text):
        return text
    return None


def _previous_query(db: Session, message: ChannelMessage) -> str | None:
    sender = (message.provider_details or {}).get("sender")
    if not isinstance(sender, str) or not sender:
        return None
    timestamp = func.coalesce(ChannelMessage.received_at, ChannelMessage.created_at)
    wishes = db.scalars(
        select(WishRequest)
        .join(ChannelMessage, ChannelMessage.message_id == WishRequest.origin_message_id)
        .where(
            WishRequest.company_id == message.company_id,
            ChannelMessage.company_id == message.company_id,
            ChannelMessage.connection_id == message.connection_id,
            ChannelMessage.conversation_id == message.conversation_id,
            ChannelMessage.direction == "inbound",
            func.lower(ChannelMessage.provider_details["sender"].astext) == sender.lower(),
            ChannelMessage.message_id != message.message_id,
            timestamp < (message.received_at or message.created_at),
        )
        .order_by(timestamp.desc(), ChannelMessage.message_id)
        .limit(20)
    )
    for wish in wishes:
        details = wish.request_details
        if task_id := details.get(_AGENT_TASK_KEY):
            task = db.scalar(
                select(AgentTask).where(AgentTask.company_id == message.company_id, AgentTask.task_id == UUID(task_id))
            )
            if (
                task
                and (request := task.input_payload.get(PUBLIC_AGENT_INPUT))
                and (query := _inheritable_query(request["query"]))
            ):
                return query
        if (rounds := details.get(_RESULT_KEY)) and (query := _inheritable_query(rounds[-1]["query"])):
            return query
    return None


def queue_eligible_gmail_sourcing(db: Session, actor: Actor, message: ChannelMessage) -> UUID | None:
    """Run inside the authorized Gmail sync transaction after the message and wish are persisted."""
    if os.getenv("SPECSYNC_GMAIL_AUTO_SOURCING") != "1" or message.direction != "inbound":
        return None
    wish = db.scalar(
        select(WishRequest).where(
            WishRequest.company_id == actor.company_id, WishRequest.origin_message_id == message.message_id
        )
    )
    if not wish or wish.status in {"resolved", "closed"} or wish.request_details.get(_AGENT_TASK_KEY):
        return None
    lines = _fresh_text(message.body_text)
    budget = _budget(lines)
    approximate_dollars = _approximate_dollars(lines) if budget is None else None
    query = _product_query(lines) or (_previous_query(db, message) if budget or approximate_dollars else None)
    if query is None:
        return None
    request = ResearchRequest(query=query, budget=budget, approximate_dollars=approximate_dollars)
    return _enqueue_agent(db, actor, wish.wish_id, request, automatic=True)
