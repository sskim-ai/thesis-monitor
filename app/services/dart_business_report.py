"""Read bounded business evidence from DART's locally irregular report XML."""
from __future__ import annotations

import bisect
import calendar
import html
import re
from datetime import date
from typing import NamedTuple

from app.services.dart_business_tables import project_table

# Only DART tags are interpreted. Plain comparisons, raw ampersands and Korean
# angle-bracket labels in prose do not alter the document hierarchy.
_TAG = re.compile(r"</?(?:P|SPAN|BR|SUP|SUB|B|U|I)(?=[\s/>])[^<>]*>", re.I)
_SECTION = re.compile(r"<(/?)SECTION-([12])(?=[\s>])[^<>]*>")
_TITLE = re.compile(r"\s*<TITLE(?:\s[^<>]*)?>(.*?)</TITLE>", re.S)
_NOTE = re.compile(r"<TITLE(?:\s[^<>]*)?>(.*?)</TITLE>", re.S)
_RELEVANT_NOTE = re.compile("영업부문|사업부문|부문별|고객과의계약|수주계약|영업수익|매출액|고객별")
_PLAIN_NOTE = re.compile(r"<P(?:\s[^<>]*)?>\s*(\d{1,2}\.\s*[^<>\n]{1,100})\s*</P>")
_BLOCK = re.compile(r"<(P|TABLE)(?=[\s>])[^<>]*>|</(P|TABLE)>")
_ROW = re.compile(r"<TR(?=[\s>])[^<>]*>((?:(?!<TR(?=[\s>])).)*?)</TR>", re.S)
_CELL = re.compile(r"<(T[DHUE])(?=[\s>])([^<>]*)>(.*?)</\1>", re.S)
_ATTR = re.compile(r'(\w+)\s*=\s*"([^"]*)"')
_TOPICS = (
    ("one_off", r"일회[성적].{0,7}(수익|손익|비용|이익|손실|매출|요인)|기저효과"),
    ("structure", r"단일\s*영업부문|최고영업의사결정자"),
    ("productivity", r"가동률.{0,25}산[정출]|생산\s*가능시간|수율.{0,20}(개선|하락)"),
    ("order", r"수주잔고|수주잔액|순증감액|신규수주"),
    ("profitability", r"수익성|영업[이손]익|이익률|원가율|품목구성|제품\s*믹스"),
    ("capacity", r"증설|생산능력|설비투자|가동률"),
    ("development", r"임상.{0,20}(완료|진행|승인)|기술이전|판매허가"),
    ("competition", r"시장점유율|기술력|경쟁우위|진입장벽|경쟁력"),
    ("growth", r"물량|신규\s*고객|매출|영업수익|수수료수익|보험손익|전력판매|공사수익"),
    ("risk", r"환율\s*변동|원재료\s*가격|위험|지급여력"),
)
_TOPICS = [(key, re.compile(rx)) for key, rx in _TOPICS]
_OUTLOOK = re.compile(
    r"예상|계획|전망|예정|목표|기대|추진할|예측|하고자|가능할|것으로\s*(보|판단)|(?:할|될|갈|질)\s*것|"
    r"가능성|겠습니다|추진전략|추진하고|가정할|수\s*있")
# A modal normally marks a possible outcome. Exempt only an attributive
# capability in a description of a service or resource already in use.
_CAPABILITY_MODIFIER = re.compile(
    r"수\s*있도록\s*지원(?=하며|하고|합니다)|신뢰할\s*수\s*있는|부담할\s*수\s*있는(?=\s*(?:책임|한도))|"
    r"(?:이용|사용|활용|대응|처리|제공|생산)할\s*수\s*있는"
    r"(?=\s*(?:경쟁력\s*있는\s*)?(?:기능|서비스|기술|설비|역량|능력|제품|시스템|시설))")
_CURRENT_ACTIVITY = re.compile(
    r"(?:제공|운영|보유|사용|활용|지원|생산|확보)(?:하고\s*있습니다|합니다)|(?:갖추고|되고)\s*있습니다|요구됩니다")
_CONDITION = re.compile(
    r"향후|앞으로|내년|내달|차기|다음\s*(?:해|달|월|분기|반기|사업연도)|"
    r"(?<![가-힣])(?!(?:화면|반면|측면|표면|도면|단면|국면|서면|대면|비대면)\b)[가-힣]+면(?=[\s,])|"
    r"(?:될|할|하는|되는|한|된|인)\s*경우|여부에\s*따라")
_HYPOTHETICAL_CHANGE = re.compile(
    r"(?:상승|하락|급등|급락|증가|감소|확대|축소|악화|개선|중단|지연|발생)"
    r"(?:하면|되면|한다면|된다면|(?:할|될)\s*경우)|"
    r"(?:늘어나|줄어들|오르|내리|커지|낮아지|높아지)면|"
    r"(?:늘어날|줄어들|오를|내릴|커질|낮아질|높아질)\s*경우")
_CAUSAL = re.compile(r"영향|기인|때문|에\s*따[라른]|힘입|에\s*따른|에\s*의해|원인|일회성|덕분|기여|반영")
# Unlike a present product description or a forecast, these are changes already
# reported for a period. Keep causal statements as attributed explanations.
_REALIZED = re.compile(r"(?:했|하였|되었|됐|졌|늘었|줄었|올랐|내렸|보였|나타났)(?:습니다|다)[.]?$")
_UNIT_OR_MIX = re.compile(r"출하|판매량|판매\s*(?:단가|가격|비중)|평균\s*판매가|(?<![A-Z])ASP(?![A-Z])|제품\s*(?:구성|믹스|비중)", re.I)
_SUPPLY_DEMAND = re.compile(r"수요|수급|공급")
_PRICE_OR_EARNINGS = re.compile(r"가격|단가|원가|매출|이익|손익|수익성")
_OPERATING_FACTOR = re.compile(r"물량|수요|공급|고객|계약|수주|생산|투자|설비|조달|비용|원가|원재료|원료|운임|운반비|인건비|수수료|환율|규제")
_BUSINESS_OUTCOME = re.compile(r"매출|이익|손익|수익성|채산성|현금\s*흐름|[적흑]자")
_DRIVER_LINK = re.compile(r"(?:확대|축소|증가|감소|개선|악화|변화|부진|강세|약세)(?:로|에|하여|하면서)|인해|인하여")
_RESULT_LINK = re.compile(r"영향으로|효과로|때문|기인|힘입|반영|에\s*따[라른]|(?:상승|하락|절감|확보|해지|지연|완화|강화)(?:으?로)")
# Look for the affected economic outcome, not the word "risk" in isolation.
_CONSTRAINT = re.compile(
    r"(?:수익(?:성)?|채산성|사업성(?:과)?|투자\s*회수|성장|현금\s*흐름|마진)"
    r"(?:[이가은는의]|에(?:\s*대한)?)?\s*(?:불확실|제약|압박|부담|악화|저하|하락)")
_DISRUPTION = re.compile(r"(?:생산|공급|조달|납품|납기|인허가|가동|공사)(?:[이가은는의]|에)?\s*(?:차질|지연|중단)")
_PERIOD_SIGNAL = re.compile(r"당(?:기|분기|반기)|이번\s*(?:분기|반기)|[1-4]\s*분기|전\s*(?:분기|년)\s*(?:대비|동기)")
_PRODUCT_SECTION = re.compile(r"주요\s*제품|매출\s*및|판매\s*(?:실적|현황)")
_REPORTED = re.compile(r"증가|감소|개선|하락|성장|상승|확대|축소|개시|완료|체결|변동")
_LIMIT = re.compile(r"비공개|영업비밀|기재하지|보안관계|산출\s*중")
_NO_SEGMENT_DISCLOSURE = re.compile(r"(?:보고)?부문별.{0,140}(?:(?:별도\s*)?공시하지|분류하여\s*집계하지)\s*않")
_GENERIC_FX = re.compile(r"(?:외환|환율\s*변동)\s*위험에\s*노출되어\s*있습니다[.]?$")
_NOTE_TEXT = re.compile(r"^(?:[※*]|주\s*\d{0,2}\s*[).:])|별도재무제표 기준|부가가치세|VAT|영업비밀|보안관계")
_TABLE_OWNER_ROLE = re.compile(r"\[(?:지배회사|(?:주요\s*)?종속회사)에\s*관한\s*사항\]")
_INLINE_TABLE_OWNER = re.compile(r"<(?:주요\s*)?종속(?:회사|기업)\s+([^<>\n]{1,60})>")


def plain(raw):
    return " ".join(html.unescape(_TAG.sub(" ", raw)).split())


class Cell(NamedTuple):
    text: str
    line: int
    tag: str
    context: str
    fact: str


def _cover(doc, corp_code, report_code):
    header = doc.partition("<BODY")[0]
    identity = re.findall(r'<COMPANY-NAME\b([^<>]*)>', header)
    form = re.findall(r'<DOCUMENT-NAME\b([^<>]*)>', header)
    forms = {"11011": ("11011", 12), "11012": ("11012", 6), "11013": ("11013", 3),
             "11014": ("11013", 9)}
    if (not re.fullmatch(r"\d{8}", corp_code) or len(identity) != 1 or
            dict(_ATTR.findall(identity[0])).get("AREGCIK") != corp_code or
            report_code not in forms or len(form) != 1 or
            dict(_ATTR.findall(form[0])).get("ACODE") != forms[report_code][0]):
        raise ValueError("dart_report_header_identity")
    cover = re.search(r"<COVER>(.*?)</COVER>", doc, re.S)
    if not cover:
        raise ValueError("dart_report_cover_missing")
    dates = {}
    for attrs in re.findall(r"<TU\s+([^<>]*)>", cover[1]):
        vals = dict(_ATTR.findall(attrs))
        key = vals.get("AUNIT")
        if key in ("PERIODFROM", "PERIODTO"):
            if key in dates or not re.fullmatch(r"\d{8}", vals.get("AUNITVALUE", "")):
                raise ValueError("dart_report_period_ambiguous")
            value = vals["AUNITVALUE"]
            dates[key] = date(int(value[:4]), int(value[4:6]), int(value[6:]))
    start, end = dates.get("PERIODFROM"), dates.get("PERIODTO")
    if (not start or not end or start.day != 1 or end.day != calendar.monthrange(end.year, end.month)[1]
            or (end.year - start.year) * 12 + end.month - start.month + 1 != forms[report_code][1]):
        raise ValueError("dart_report_period_mismatch")
    terms = set(re.findall(r"제\s*(\d+)\s*기", cover[1]))
    return start.isoformat(), end.isoformat(), next(iter(terms)) if len(terms) == 1 else None


def _areas(doc):
    chapter, sub, start = "", "", 0
    for cut in _SECTION.finditer(doc):
        if chapter and cut.start() > start:
            yield chapter, sub, start, cut.start()
        if not cut[1]:
            title = _TITLE.match(doc, cut.end())
            name = plain(title[1]) if title else ""
        else:
            name, title = "", None
        if cut[2] == "1":
            chapter, sub = name, ""
        else:
            sub = name
        start = title.end() if title is not None else cut.end()


def _blocks(doc, start, stop):
    # Report templates do not nest data TABLEs. Discard an unfinished table at
    # the next one rather than consuming rows from both into a synthetic grid.
    table = para = None
    for tag in _BLOCK.finditer(doc, start, stop):
        if tag[1] == "TABLE":
            table, para = tag.start(), None
        elif tag[2] == "TABLE" and table is not None:
            yield "table", table, tag.end()
            table = None
        elif table is None and tag[1] == "P":
            para = tag.end()
        elif table is None and tag[2] == "P" and para is not None:
            yield "text", para, tag.start()
            para = None


def _grid(raw, offset, lineno):
    rows, pending = [], {}
    for row_match in _ROW.finditer(raw):
        row = {c: cell for c, (left, cell) in pending.items()}
        pending = {c: (left - 1, cell) for c, (left, cell) in pending.items() if left > 1}
        col = 0
        body = row_match[1]
        cells = list(_CELL.finditer(body))
        if len(cells) != len(re.findall(r'<T[DHUE](?=[\s>])', body)):
            return []
        for match in cells:
            while col in row:
                col += 1
            attr = dict(_ATTR.findall(match[2]))
            rs, cs = attr.get("ROWSPAN", "1"), attr.get("COLSPAN", "1")
            if (not rs.isdecimal() or not cs.isdecimal() or len(rs) > 3 or len(cs) > 2
                    or not 1 <= int(rs) <= 200 or not 1 <= int(cs) <= 64 or col + int(cs) > 80):
                return []
            cell = Cell(plain(match[3]), lineno(offset + row_match.start(1) + match.start()),
                        match[1], attr.get("ACONTEXT", ""), attr.get("ACODE", ""))
            for c in range(col, col + int(cs)):
                if c in row:
                    return []
                row[c] = cell
                if int(rs) > 1:
                    pending[c] = (int(rs) - 1, cell)
            col += int(cs)
        if not row or set(row) != set(range(len(row))):
            return []
        rows.append([row[c] for c in range(len(row))])
    if (pending or not rows or len({len(row) for row in rows}) != 1
            or len(rows) != len(re.findall(r"<TR(?=[\s>])", raw))):
        return []
    return rows


# A report can switch from the parent to a named subsidiary mid-paragraph.
# Keep an explicit nearby heading and subject alongside its original sentence.
_SCOPE_MARKER = re.compile(r"\[[^\[\]\n]{1,64}\]")
_SOURCE_SUBJECT = re.compile(
    r"^(?:(?:당사(?:의)?\s*)?(?:주요\s*)?(?:종속(?:회사|기업)|자회사)(?:인)?\s*)?"
    r"((?:㈜|\(주\))?[^\W\d_][\w&·ㆍ]{1,28}?)(?:은|는)\s+")
_HEADING = re.compile(r"^[■●◆]\s*[^.]{1,100}$|^(?:[가-힣]\.\s*)[^.]{1,45}(?:부문|사업)$")
_DIVISION_COMPANY = re.compile(_SCOPE_MARKER.pattern + r"\s*[■●◆]\s*[\w㈜()&·ㆍ -]{1,60}")
_DIVISION_ONLY = re.compile(r"\[[^\[\]]{0,60}(?:부문|사업부)\s*\]")
_LEGAL_FORM = r"(?:㈜|\(주\)|주식회사)"
_NAMED_COMPANY = re.compile(_LEGAL_FORM + r"|(?:대상|해당)회사\s*[:：]")
_BARE_COMPANY = re.compile(
    r"(?:(?:\d{1,2}|[가-힣])[.)]\s*)?"
    rf"({_LEGAL_FORM}\s*[\w&·ㆍ-]{{1,40}}|[\w&·ㆍ-]{{1,40}}\s*{_LEGAL_FORM})"
    r"(?:\s*\d{1,2}\)\s*[^.!?]{1,25})?")
_COMPANY_LIST = re.compile(rf"(?:{_LEGAL_FORM}[^\]]+?(?:[,;]|\s및\s).*?{_LEGAL_FORM}"
                          r"|(?:대상|해당)회사\s*[:：].+?(?:[,;]|\s및\s))")


def source_heading(text):
    text = text.strip()
    bare = _BARE_COMPANY.fullmatch(text)
    if bare:
        return bare[1]
    if (_SCOPE_MARKER.fullmatch(text) or _HEADING.fullmatch(text)
            or _DIVISION_COMPANY.fullmatch(text)
            or re.fullmatch(r"\[[^]]{1,60}\]\s*(?:대상|해당)회사\s*[:：]\s*.{1,60}", text)):
        return text
    return ""


def _continuing_heading(label):
    if (_DIVISION_COMPANY.fullmatch(label) or _NAMED_COMPANY.search(label) or _DIVISION_ONLY.fullmatch(label)
            or re.fullmatch(r"[■●◆]\s*[\w&·ㆍ-]{2,40}", label)):
        return label
    return ""


def _sentences(raw, heading=""):
    offset = 0
    named = ""
    sentences = []
    for chunk in re.split(r"</?SPAN(?=[\s>])[^<>]*>|<BR\s*/?>|\n", raw, flags=re.I):
        pos = raw.find(chunk, offset) if chunk else offset
        offset = pos + len(chunk)
        content = plain(chunk)
        label = source_heading(content)
        if label:
            heading, named = label, ""
            continue
        if content.startswith(("[", "■", "●", "◆")):
            # An incomplete or unfamiliar heading still ends the preceding scope.
            heading = named = ""
        for sentence in re.split(r"(?<=[다요음임됨함][.!?])\s*|(?<=[.!?])\s+(?!\d)", content):
            marker = _SCOPE_MARKER.match(sentence)
            if marker:
                heading, named = marker[0], ""
            lead = sentence[marker.end():] if marker else sentence
            explicit = _SOURCE_SUBJECT.match(lead)
            if explicit and (marker or explicit.start(1) or re.match(r"[A-Z㈜(]", explicit[1])):
                if (not marker and explicit[1] not in heading and not _DIVISION_ONLY.fullmatch(heading)
                        and _continuing_heading(heading)):
                    heading = ""
                named = explicit[0].strip()[:-1]
            if (not named and _COMPANY_LIST.search(heading)
                    and re.search(r"당사|(?:^|\s)회사(?:는|의|가|에서)", sentence)):
                # A first-person claim under a list of companies has no single stated actor.
                continue
            prefix = " ".join(s for s in (heading, named) if s and s not in sentence)
            if 18 <= len(sentence) <= 350 and len(prefix) + len(sentence) <= 347:
                sentences.append((sentence, pos, prefix))
    return sentences, _continuing_heading(heading)


def _text_candidate(sentence, section, scope, line, prefix, report_end=""):
    matched = [topic for topic, rx in _TOPICS if rx.search(sentence)]
    years = re.findall(r"(?:20|['’])(\d{2})\s*년", sentence)
    # An unlabelled annual result in a market-history paragraph can refer to an
    # earlier year. Prefer a stated period or the filing's own sales/product section.
    period = (report_end[2:4] in years if years else
              _PERIOD_SIGNAL.search(sentence) or _PRODUCT_SECTION.search(section)
              or re.search(r"출하량|판매량", sentence) and re.search(r"단가|판매\s*비중|가격|ASP", sentence, re.I))
    causal = _CAUSAL.search(sentence)
    operating_factor = _OPERATING_FACTOR.search(sentence)
    outcome = _BUSINESS_OUTCOME.search(sentence)
    unit_or_mix = _UNIT_OR_MIX.search(sentence)
    product_change = (unit_or_mix
                      or _SUPPLY_DEMAND.search(sentence) and _PRICE_OR_EARNINGS.search(sentence))
    link = _DRIVER_LINK.search(sentence)
    driver = (period and _REALIZED.search(sentence)
              and (_REPORTED.search(sentence) or re.search(r"[적흑]자(?:로)?\s*전환", sentence))
              and (product_change and (causal or link)
                   or operating_factor and outcome and (link or _RESULT_LINK.search(sentence))))
    constraint = ((not years or report_end[2:4] in years) and operating_factor
                  and (_CONSTRAINT.search(sentence) or (outcome or unit_or_mix) and _DISRUPTION.search(sentence)))
    if driver and not matched:
        matched = ["operating_driver"]
    if constraint and not matched:
        matched = ["operating_constraint"]
    if (not matched or re.search(r"(참조|참고)하시|다음과 같", sentence) and "structure" not in matched
            or not re.search(r"(다[.?!]?|함[.]?|음[.]?|되었습니다[.]?|입니다[.]?)$", sentence)):
        return None
    if re.search(r"재무적 성과에 영향을 미치는 잠재적 위험|위험관리의 목적|위험을 회피할 목적", sentence):
        return None
    if _NO_SEGMENT_DISCLOSURE.search(sentence) or (
            _GENERIC_FX.search(sentence) and not re.search(r"\d|손실|손익|차손|차익|손상|원가율|이익률", sentence)):
        return None
    if "최고영업의사결정자" in sentence and re.search(r"제외한.{0,15}자산을.{0,15}부문에\s*배분", sentence):
        return None
    topic = matched[0]
    classification = "COMPANY_REPORTED_OBSERVATION"
    # Joined comparative periods such as 전년동기대비 do not contain a forecast.
    outlook_text = re.sub(r"(분기|동기|반기|전기|당기)대비", r"\1 대비", sentence)
    if _CURRENT_ACTIVITY.search(sentence) and not _CONDITION.search(sentence):
        outlook_text = _CAPABILITY_MODIFIER.sub("", outlook_text)
    if _OUTLOOK.search(outlook_text) or (outcome and _HYPOTHETICAL_CHANGE.search(sentence) and not _REALIZED.search(sentence)):
        classification = "MANAGEMENT_OUTLOOK_OR_ESTIMATE"
    elif _LIMIT.search(sentence):
        classification = "DISCLOSURE_LIMIT"
    elif driver or causal or re.search(r"경쟁력|경쟁우위|산정|산출|평가합니다", sentence):
        classification = "MANAGEMENT_EXPLANATION"
    score = (10 + min(3, len(matched)) + 6 * bool(_REPORTED.search(sentence))
             + 6 * bool(causal) - 8 * (classification == "MANAGEMENT_OUTLOOK_OR_ESTIMATE")
             + 30 * (topic in ("one_off", "structure", "productivity"))
             + 14 * ("순증감액" in sentence) + 5 * bool(re.search(r"당사|당분기|당기|당반기|지난해|전년|당사의|기록|시현", sentence))
             + 5 * bool(re.search(r"인해|회복|증감|물량|전년|신규\s*(거래|계약|수주)", sentence))
             - 8 * bool(re.search(r"환경에 노출|파생상품|하는 산업|통계|국내총생산|한국경제", sentence)))
    attributed_driver = driver and classification == "MANAGEMENT_EXPLANATION"
    if attributed_driver:
        # Separate changes can apply to different products in the same paragraph.
        # Deduplicate the original scoped sentence and retain room for other topics.
        topic = ("operating_driver", prefix, sentence)
    elif constraint:
        topic = "risk"
    elif (topic == "risk" and "위험관리" in section and re.search(r"위험으로서|위험을\s*(?:관리|최소화|회피|정의)", sentence)
          and not re.search(r"\d+(?:[.,]\d+)?\s*(?:%|원|배)", sentence)):
        score -= 8
    if attributed_driver or constraint:
        # Rank the explanation of a realized result and a specific business
        # constraint on equal terms. Ranking alone never changes evidence roles.
        score += 22
    return score, topic, dict(section=section, scope=scope, line=line, source_text=sentence,
                              classification=classification, excerpt=f"{prefix} — {sentence}" if prefix else sentence)


def _scoped(doc, chapter, sub, start, stop, *, economic_tables=False, comparison_tables=False):
    if re.match(r"II\s*\.", chapter) and "사업" in chapter:
        yield sub or chapter, "business_section", start, stop
    elif re.match(r"III\s*\.", chapter) and "주석" in sub:
        scope = "consolidated" if "연결" in sub else "separate"
        title, begin = sub, start
        markers = list(_NOTE.finditer(doc, start, stop))
        # Some reports label accounting notes with plain numbered paragraphs.
        # Only use the alternative when the original TITLE boundary is absent.
        relevant = (re.compile(_RELEVANT_NOTE.pattern + r"|부문정보|주요고객") if economic_tables else _RELEVANT_NOTE)
        if comparison_tables:
            relevant = re.compile(relevant.pattern + r"|현금흐름")
        if economic_tables and not markers:
            markers = list(_PLAIN_NOTE.finditer(doc, start, stop))
        for note in markers:
            if relevant.search(title.replace(" ", "")):
                yield title, scope, begin, note.start()
            title, begin = plain(note[1]), note.end()
        if relevant.search(title.replace(" ", "")):
            yield title, scope, begin, stop


def _notes(text):
    parts = [s for s in re.split(r"(?<=다\.)\s+|(?<=니다\.)", text) if _NOTE_TEXT.search(s.strip())]
    return [s.strip() for s in parts if 3 <= len(s.strip()) <= 220][:2]


def _select(candidates, limit):
    selected, seen = [], set()
    contracts = drivers = 0
    for score, key, obj in sorted(candidates, key=lambda x: -x[0]):
        if key in seen:
            continue
        if isinstance(key, tuple) and key[0] == "operating_driver":
            if drivers == 3:
                continue
            drivers += 1
        if obj.get("classification") == "CONTRACT_TERMS":
            if contracts == 3:
                continue
            contracts += 1
        seen.add(key)
        selected.append(obj)
        if len(selected) == limit:
            break
    return selected


_ALLOCATION_SECTION = re.compile(r"배당|주식의\s*총수|자기\s*주식|기업\s*가치\s*제고|주주\s*환원|작성기준일\s*이후")
_ALLOCATION_TOPICS = (
    ("value_plan", re.compile(r"기업\s*가치\s*제고\s*(?:계획|목표|이행)|밸류업\s*(?:계획|이행)")),
    ("retirement", re.compile(r"(?:자기\s*주식|자사주).{0,90}(?:소각|취득|매입|처분)")),
    ("payout", re.compile(r"주주\s*환원|배당\s*정책|결산\s*배당|배당\s*성향|정규\s*배당")),
    ("debt", re.compile(r"차입금.{0,24}(?:상환|감축)|금융비용.{0,24}(?:절감|감축)")),
)


def _capital_passages(doc, section, begin, end, lineno, report_year):
    """Complete narrative only. Preserve negations, dates and reference-only language."""
    for kind, a, b in _blocks(doc, begin, end):
        if kind != 'text':
            continue
        # DART can split a date inside a reference across inline spans.
        raw = re.sub(r'(?<=</SPAN>)\s+(?=<A\b)', '', doc[a:b], flags=re.I)
        raw = re.sub(r'</?(?:A|SPAN|B|I|U|SUP|SUB)(?=[\s/>])[^<>]*>', '', raw, flags=re.I)
        paragraph = plain(raw)
        paragraph = re.sub(r'^.{0,45}배당정책에 관한 사항\s+', '', paragraph)
        if '<' in paragraph or '>' in paragraph:
            continue
        for passage in re.split(r'(?<=[다요]\.)(?=\s*\S)', paragraph):
            passage = passage.strip()
            if not 24 <= len(passage) <= 340 or not passage.endswith(('.', '니다')):
                continue
            topic = next((k for k, rx in _ALLOCATION_TOPICS if rx.search(passage)), None)
            if topic is None or not re.search(r'당사|회사|이사회|실시|시행|결의|처리|결정|지급|계획|완료|공시|추진|소각|취득|상환|매입', passage):
                continue
            linked = bool(re.search(r'참고|참조|공시를?\s*확인', passage))
            executed = re.search(r'(?:소각|지급|매입|상환|실시|완료)(?:하였|했)|연속\s*결산배당', passage)
            planned = (_OUTLOOK.search(passage) or re.search(r'향후|예정|목표|검토|할 계획', passage)
                       or (not executed and re.search(r'정책|결의|결정', passage)))
            classification = ('DISCLOSURE_LIMIT' if linked else 'MANAGEMENT_OUTLOOK_OR_ESTIMATE'
                              if planned else 'COMPANY_REPORTED_OBSERVATION')
            if linked:
                topic = 'policy_reference'
            rank = 3 * bool(executed) + 5 * (report_year in passage) - 2 * linked
            rank += 2 * bool(re.search(r'환원할 계획|배당을 유지|재원으로', passage))
            rank += 2 * bool(re.search(r'정책|이행|수립|재원|공시|소각', passage))
            yield rank, topic, dict(section=section, scope='capital_allocation', line=lineno(a),
                                     source_text=passage, classification=classification, excerpt=passage)


def parse_dart_business_report(xml: bytes, *, corp_code: str, report_code: str, revenue_periods=None,
                               comparison_proofs=None, comparison_diagnostics=False) -> dict:
    doc = xml.decode("utf-8-sig")
    if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", doc, re.I):
        raise ValueError("dart_report_doctype")
    start, end, term = _cover(doc, corp_code, report_code)
    newlines = [m.start() for m in re.finditer(r"\n", doc)]
    def lineno(pos):
        return bisect.bisect_left(newlines, pos) + 1
    texts, numbers, sections = [], [], []
    capital = []
    economic_tables = revenue_periods is not None
    for chapter, sub, begin, stop in _areas(doc):
        if economic_tables and _ALLOCATION_SECTION.search(sub or chapter):
            capital.extend(_capital_passages(doc, sub or chapter, begin, stop, lineno, end[:4]))
        if not re.match(r"I[IV]*\s*\.", chapter):
            continue
        if sub and ("주석" in sub or chapter.startswith("II.") or chapter.startswith("IV.")):
            sections.append(dict(chapter=chapter, title=sub, line=lineno(begin)))
        for section, scope, a, b in _scoped(doc, chapter, sub, begin, stop, economic_tables=economic_tables):
            previous = []
            caption_lines = {}
            business_heading = ""
            table_owner, awaiting_owner = "", False
            financial_subsection_owner, awaiting_financial_owner = "", False
            blocks = list(_blocks(doc, a, b))
            for i, (kind, p, q) in enumerate(blocks):
                raw = doc[p:q]
                if kind == "text":
                    paragraph = plain(raw)
                    if not paragraph:
                        continue
                    if owner := _INLINE_TABLE_OWNER.fullmatch(paragraph):
                        table_owner, awaiting_owner = owner[1], False
                    elif _TABLE_OWNER_ROLE.fullmatch(paragraph):
                        table_owner, awaiting_owner = "", True
                    elif _SCOPE_MARKER.fullmatch(paragraph):
                        table_owner = paragraph[1:-1].strip() if awaiting_owner else ""
                        awaiting_owner = False
                    elif awaiting_owner:
                        awaiting_owner = False
                    # Explicit numbered subsidiary business subsection, with a
                    # following named company header. Keep this independent of
                    # existing table_owner so other table selection is unchanged.
                    if re.fullmatch(r"\d+-\d+\.\s*영업의\s*현황", paragraph):
                        financial_subsection_owner, awaiting_financial_owner = "", True
                    elif _SCOPE_MARKER.fullmatch(paragraph):
                        financial_subsection_owner = paragraph[1:-1].strip() if awaiting_financial_owner else ""
                        awaiting_financial_owner = False
                    elif awaiting_financial_owner:
                        awaiting_financial_owner = False
                    lead = source_heading(previous[-1]) if previous else ""
                    # Company headings span data tables. Unit/period hints stay local to each table.
                    sentences, last_heading = _sentences(raw, business_heading or lead)
                    if scope == "business_section":
                        # Some XML paragraphs split a single literal heading across styled spans.
                        if _SCOPE_MARKER.fullmatch(paragraph) or _DIVISION_COMPANY.fullmatch(paragraph):
                            last_heading = _continuing_heading(paragraph)
                        business_heading = last_heading
                    for sentence, rel, prefix in sentences:
                        row = _text_candidate(sentence, section, scope, lineno(p + rel), prefix, end)
                        if row:
                            texts.append(row)
                    previous = (previous + [paragraph])[-2:]
                    caption_lines = {s: caption_lines.get(s, lineno(p)) for s in previous}
                    continue
                rows = _grid(raw, p, lineno)
                if not rows:
                    previous = []
                    caption_lines = {}
                    continue
                if scope != "business_section":
                    for row in rows:
                        for cell in dict.fromkeys(row):
                            if len(cell.text) < 35 or not cell.tag == "TE":
                                continue
                            for sentence, _, prefix in _sentences(cell.text)[0]:
                                candidate = _text_candidate(sentence, section, scope, cell.line, prefix, end)
                                if candidate:
                                    score, topic, obj = candidate
                                    texts.append((score + (5 if scope == "consolidated" else -4), topic, obj))
                head = " ".join(dict.fromkeys(cell.text for row in rows for cell in row)) if len(rows) <= 2 else ""
                if len(head) <= 220 and "단위" in head and not re.search(r"\d[,.]\d{3}", head):
                    previous.append(head)
                    continue
                notes = []
                qualifiers = []
                for k, x, y in blocks[i+1:i+4]:
                    chunk = doc[x:y]
                    if k == "text":
                        content = plain(chunk)
                        if not content:
                            continue
                        notes = _notes(content)
                    elif len(chunk) < 6000:
                        content = " ".join(dict.fromkeys(c.text for r in _grid(chunk, x, lineno) for c in r))
                        notes = _notes(content)
                    break
                for k, x, y in blocks[i+1:i+4]:
                    if k != "text":
                        break
                    content = plain(doc[x:y])
                    if not content:
                        continue
                    if not _NOTE_TEXT.match(content):
                        break
                    qualifiers.append(content)
                text_rows, numeric_rows = project_table(rows, section, scope, previous, notes, start, end, term,
                    next((s for s in reversed(previous) if source_heading(s)), ""),
                    table_owner=table_owner, qualifiers=qualifiers,
                    financial_owner=table_owner or financial_subsection_owner)
                texts.extend(text_rows)
                numbers.extend(numeric_rows)
                if economic_tables:
                    from app.services.dart_business_tables import _header_rows
                    from app.services.dart_economic_tables import additional_tables
                    n = _header_rows(rows)
                    if 0 < n < len(rows):
                        headers = [" / ".join(dict.fromkeys(r[c].text for r in rows[:n] if r[c].text))
                                   for c in range(len(rows[0]))]
                        numbers.extend(additional_tables(rows[n:], headers, section, scope, previous, notes,
                            start, end, term, revenue_periods=revenue_periods, caption_lines=caption_lines))
                previous = []
                caption_lines = {}
    if not sections:
        raise ValueError("dart_report_sections_missing")
    # Keep complete proof-bound tables as a group under a byte budget. Retain
    # the existing ordinary KPI selection; do not squeeze out an older metric
    # just because a new group has many rows.
    import json
    from app.services.dart_financial_sector import VERSION as financial_version
    financial = [r for r in numbers if r[2].get('selection_version') == financial_version]
    selected = _select([r for r in numbers if not r[2].get('table_group')
                        and r[2].get('selection_version') != financial_version], 12)
    # Do not displace existing operating/KPI evidence with finance-specific
    # rows. Reject conflicting values for the same metric, scope and period.
    by_key = {}
    for score, key, record in financial:
        by_key.setdefault(key, set()).add(record['value'])
    selected.extend(_select([r for r in financial if len(by_key[r[1]]) == 1], 8))
    groups = {}
    for score, key, obj in numbers:
        if obj.get('table_group'):
            groups.setdefault(obj['table_group'], []).append(obj)
    used = 0
    for rows in groups.values():
        cost = len(json.dumps(rows, ensure_ascii=False).encode('utf-8'))
        if used + cost <= 16 * 1024:
            keys = {(r['metric'], r['subject'], r['scope'], r['period_start'], r['period_end'], r['line']) for r in rows}
            selected = [r for r in selected if (r['metric'], r['subject'], r['scope'], r['period_start'], r['period_end'], r['line']) not in keys]
            selected.extend(rows)
            used += cost
    result = dict(period_start=start, period_end=end, sections=sections,
                  texts=_select(texts, 8), numbers=selected)
    # Keep the admitted business passages. Bound only the additional evidence.
    seen = {row['excerpt'] for row in result['texts']}
    result['texts'].extend(row for row in _select(capital, 2) if row['excerpt'] not in seen)
    if comparison_proofs or comparison_diagnostics:
        from app.services.dart_batch2_context import collect_groups
        diagnostic = {} if comparison_diagnostics else None
        groups = collect_groups(doc, start, end, term, lineno, comparison_proofs or {}, diagnostics=diagnostic)
        if groups:
            result['texts'].extend(groups)
        if diagnostic is not None:
            result['comparison_coverage'] = diagnostic
    return result
