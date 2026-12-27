"""Project only report cells with identifiable dimensions, period and unit."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

_AMOUNT = re.compile(r"[-+−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
_SCALE = {"조원": 10**12, "억원": 10**8, "백만원": 10**6, "천원": 1000, "원": 1,
          "백만달러": 10**6, "천달러": 1000, "달러": 1, "USD": 1}
_MONEY = "|".join(_SCALE)
_HEADER_WORDS = re.compile(r"구분|품목|영업부문|사업부문|해당회사|제\d+기|당분기|기초|사업|사업소(?:\(사업부문\))?|사업장")
_DATE = re.compile(r"(20\d\d)[.년/-]\s*(\d{1,2})[.월/-]\s*(\d{1,2})\s*일?")
_ORDER_METRICS = (("이월수주잔액", "opening_backlog"), ("당기수주금액", "new_orders"),
                  ("순증감액", "net_order_change"), ("수주잔고", "closing_backlog"))
_SUBJECT_HEADERS = {"구분", "사업", "품목", "제품", "사업부문", "부문", "해당회사", "계열사명", "회사명", "서비스"}
_PRODUCT = {"생산능력": "production_capacity", "생산실적": "production_output", "가동률": "utilization_rate"}
_CONTRACT_EXCERPT_LIMIT = 350
_CONTRACT_CONDITIONS = re.compile(r"마일스톤|로열티|조건부|달성\s*시|해지|종료|위약금|반환")


def compact(text):
    return re.sub(r"\s+", "", text)


def amount_digits(raw):
    value = compact(raw).replace("−", "-")
    if value.startswith("(") and value.endswith(")"):
        value = "-" + value[1:-1]
    if not _AMOUNT.fullmatch(value):
        return None
    digits = value.replace(",", "")
    if len(digits) > 16:
        return None
    return digits


def _numeric(raw):
    digits = amount_digits(raw)
    if digits is None:
        return None
    return float(digits) if "." in digits else int(digits)


def _unit(label):
    clean = compact(label)
    match = re.search(r"단위[:：]([^\)）]+)", clean)
    if not match:
        return None
    items = re.findall(_MONEY, match[1])
    # Do not silently select KRW from a multi-currency or mixed-quantity table.
    residual = re.sub(_MONEY + r"|[%％,·/]", "", match[1])
    if len(items) == 1 and not residual:
        u = items[0]
        return ("USD" if "달러" in u or u == "USD" else "KRW", _SCALE[u])
    if match[1].strip(" ,") == "배치":
        return ("배치", 1)
    return None


def _current(header, term, start, end):
    h = compact(header)
    if re.search(r"전기|전분기|전년|전반기|예상|계획|추정|전망|목표", h):
        return False
    years = set(re.findall(r"(20\d\d)(?:년|\.)", h))
    terms = set(re.findall(r"제(\d+)기", h))
    if (terms and terms != {term}) or (years and years != {end[:4]}):
        return False
    months = (int(end[:4]) - int(start[:4])) * 12 + int(end[5:7]) - int(start[5:7]) + 1
    quarters = {int(q) for q in re.findall(r"([1-4])분기", h)}
    if quarters and quarters != {months // 3}:
        return False
    return bool(terms or years or re.search("당분기|당반기|당기", h))


def _date_values(text):
    result = set()
    for y, m, d in _DATE.findall(text):
        try:
            result.add(date(int(y), int(m), int(d)).isoformat())
        except ValueError:
            return {"invalid"}
    return result


def _role(header, context, start, end, annual_neighbors):
    h = compact(header)
    months = (int(end[:4])-int(start[:4]))*12 + int(end[5:7])-int(start[5:7])+1
    dates = _date_values(h)
    if dates and (end not in dates or not dates.issubset({start, end})):
        return None
    if "누적" in h or (not re.search(r"3개월|당분기(?!누적)", h) and "누적" in context):
        return "report_to_date", start, end
    if "3개월" in h or months == 3:
        last = date.fromisoformat(end)
        q = (last.year*12 + last.month-1) - 2
        return "single_quarter", date(q//12, q%12+1, 1).isoformat(), end
    if dates == {start, end}:
        return "report_to_date", start, end
    if months == 12 and not re.search(r"분기|반기", h):
        return "full_year", start, end
    if annual_neighbors and re.search(r"[1-4]분기|반기", h):
        return "report_to_date", start, end
    return None


def _header_rows(rows):
    n = 0
    while n < len(rows) and all(c.tag == "TH" for c in rows[n]):
        n += 1
    if n:
        return n
    first = [compact(c.text) for c in rows[0]]
    if not any(_HEADER_WORDS.fullmatch(s) for s in first):
        return 0
    merged = len(set(rows[0])) < len(rows[0])
    if merged and len(rows) > 1 and any(compact(c.text) in ("금액", "수량", "비중") for c in rows[1]):
        return 2
    return 1


def _number(metric, subject, value, units, raw_unit, period, cell, header, row_header,
            section, scope, notes):
    return dict(metric=metric, subject=subject, value=value, unit=units[0], unit_scale=units[1],
                unit_label=raw_unit, period_role=period[0], period_start=period[1], period_end=period[2],
                row_header=row_header, column_header=header, line=cell.line, section=section,
                scope=scope, notes=notes, classification="REPORTED_TABLE_VALUE",
                source_text=f"{row_header} | {header} | {cell.text}")


def _reported_ratio(raw, numerator, denominator):
    """Use the printed percent only after reconciling its disclosed operands."""
    literal = raw.rstrip("%％").strip()
    digits = amount_digits(literal)
    if digits is None or not 0 <= numerator <= denominator or denominator <= 0:
        return None
    printed = Decimal(digits)
    if (Decimal(numerator) * 100 / Decimal(denominator)).quantize(
            Decimal(1).scaleb(printed.as_tuple().exponent), rounding=ROUND_HALF_UP) != printed:
        return None
    return float(printed)


def _operating_day_ratios(rows, headers, section, scope, owner, raw_unit, notes, start, end):
    if (len(headers) != 4 or not owner
            or not re.fullmatch(r"\(?단위[:：]일[,·][%％]\)?", compact(raw_unit))):
        return []
    site, available, operating, ratio = map(compact, headers)
    if (not re.fullmatch(r"사업소(?:\(사업부문\))?|사업장|시설", site)
            or not re.fullmatch(r"(?:연간)?누계가동가능일(?:수)?", available)
            or not re.fullmatch(r"(?:연간)?누계실제가동일(?:수)?", operating)
            or not re.fullmatch(r"(?:평균)?가동률(?:\([%％]\)|\*)?", ratio)):
        return []
    proof_note = next((n for n in notes if
        re.search(r"(?:실제)?가동일(?:수)?[÷/].{0,8}가동가능일", compact(n))), None)
    if not proof_note:
        return []
    span = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    observed = []
    for name, planned, used, rate in rows:
        possible, actual = _numeric(planned.text), _numeric(used.text)
        if (not name.text or compact(name.text) in {"계", "합계", "소계", "총계"}
                or len(name.text) > 60 or type(possible) is not int or type(actual) is not int
                or possible > span or not rate.text.endswith(("%", "％"))):
            continue
        value = _reported_ratio(rate.text, actual, possible)
        if value is None:
            continue
        period = ("report_to_date", start, end)
        subject = f"{owner} / {name.text}"
        record = _number("utilization_rate", subject, value, ("pct", 1), raw_unit, period,
                         rate, headers[-1], name.text, section, scope, [proof_note])
        record["source_text"] += f" | {headers[2]} {used.text} / {headers[1]} {planned.text}"
        observed.append((63, ("utilization_rate", subject, scope, period), record))
    return observed


def _regulatory_capital_ratio(rows, headers, section, scope, owner, prior, raw_unit, qualifiers,
                              start, end, term):
    if (not owner or not any(re.search(r"BIS\s*기준.*자기자본비율", text, re.I) for text in prior)
            or not re.fullmatch(rf"\(?단위[:：](?:십억원|{_MONEY})[,·][%％](?:[,·]%p)?\)?", compact(raw_unit))
            or not any(re.search(r"(?:Basel|바젤)\s*(?:III|Ⅲ|3)\b", text, re.I) for text in qualifiers)):
        return []
    current = [i for i, label in enumerate(headers[1:], 1) if _current(label, term, start, end)]
    measures = {compact(r[0].text).lower(): r for r in rows}
    matched = [(m, row) for label, row in measures.items()
               if (m := re.fullmatch(r"보통주자본비율\(([a-z]+\d*)/([a-z]+\d*)\)", label))]
    if len(measures) != len(rows) or len(current) != 1 or len(matched) != 1:
        return []
    index = current[0]
    formula, ratio = matched[0]
    capital = measures.get(f"보통주자본({formula[1]})")
    risk = measures.get(f"위험가중자산({formula[2]})")
    if not capital or not risk:
        return []
    own, weighted = _numeric(capital[index].text), _numeric(risk[index].text)
    if type(own) is not int or type(weighted) is not int:
        return []
    value = _reported_ratio(ratio[index].text, own, weighted)
    if value is None:
        return []
    notes = ["바젤 자본적정성 기준"]
    if "잠정" in headers[index] or any("잠정" in n for n in qualifiers):
        notes.append("잠정 기준 공시")
    period = ("point_in_time", end, end)
    metric = "regulatory_common_equity_tier1_ratio"
    record = _number(metric, owner, value, ("pct", 1), raw_unit, period, ratio[index],
                     headers[index], ratio[0].text, section, scope, notes)
    record["source_text"] += f" | {capital[0].text} {capital[index].text} / {risk[0].text} {risk[index].text}"
    return [(67, (metric, owner, scope, period), record)]


def _contracts(rows, section, scope, prior, end):
    if len(rows[0]) != 2:
        return [], []
    fields = {compact(r[0].text): r[1] for r in rows}
    if (len(fields) != len(rows) or "계약내용" not in fields or
            not ("계약상대방" in fields and ("총계약금액" in fields or "총계약금" in fields))):
        return [], []
    title = next((p for p in reversed(prior) if re.search(r"(품목|계약명)\s*[:：]", p) and len(p) <= 100), "")
    if not title:
        return [], []
    subject = re.split(r"(?:품목|계약명)\s*[:：]", title)[-1].strip()
    if not subject:
        return [], []
    numeric = []
    for labels, metric in [(("총계약금액", "총계약금"), "contract_stated_total"),
                           (("지급금액",), "contract_payments_made"),
                           (("수취금액", "수령금액"), "contract_payments_received")]:
        key = next((k for k in labels if k in fields), None)
        if not key:
            continue
        cell = fields[key]
        v = compact(cell.text)
        if metric == "contract_stated_total":
            m = re.fullmatch(r"(" + _AMOUNT.pattern + r")(" + _MONEY + r")", v)
        else:
            if re.search(r"예정|조건부|예상|계획|가능|한도", v):
                continue
            total = r"(?:누적|합계|총)(" + _AMOUNT.pattern + r")(" + _MONEY + r")"
            totals = list(re.finditer(total, v))
            if len(totals) != 1 or totals[0].end() != len(v) or re.search(r"\[[^]]+\]", v):
                continue
            m = totals[0]
        if m:
            u = _unit("단위:" + m[2])
            value = _numeric(m[1])
            if u is not None and value is not None:
                obj = _number(metric, subject, value, u, m[2], ("point_in_time", end, end),
                              cell, key, subject, section, scope, [])
                numeric.append(obj)
    texts = []
    term_cell = fields.get("계약조건")
    substantial_terms = bool(term_cell and _CONTRACT_CONDITIONS.search(term_cell.text))
    labels = ("계약상대방", "계약내용", "개발진행경과", "계약조건")
    context = {label: f"{label}: {fields[label].text}" for label in labels if label in fields}
    excerpt = subject + " — " + " / ".join(context.values())
    anchor = fields["계약내용"]
    if substantial_terms:
        anchor = term_cell
        if len(excerpt) > _CONTRACT_EXCERPT_LIMIT:
            # An overlong table can still supply an attributed, complete terms
            # cell. Other labelled cells must fit intact or stay in the source.
            excerpt = subject + " — " + context["계약상대방"] + " / " + context["계약조건"]
            for label in ("계약내용", "개발진행경과"):
                if label in context and len(excerpt) + 3 + len(context[label]) <= _CONTRACT_EXCERPT_LIMIT:
                    excerpt += " / " + context[label]
        if "회계처리방법" in fields:
            accounting = " / 회계처리방법: " + fields["회계처리방법"].text
            if len(excerpt) + len(accounting) <= _CONTRACT_EXCERPT_LIMIT:
                excerpt += accounting
    if len(excerpt) <= _CONTRACT_EXCERPT_LIMIT:
        score = 52 + len(numeric) * 12 + 4 * bool(re.search(r"임상\s*[1-4]상", excerpt))
        score += 12 * substantial_terms
        texts.append((score, ("contract_terms", subject), dict(section=section, scope=scope,
            line=anchor.line, classification="CONTRACT_TERMS", excerpt=excerpt, source_text=excerpt,
            **({"contract_subject": subject} if substantial_terms else {}))))
    return texts, [(52 + len(numeric)*12, (r["metric"], subject, scope), r) for r in numeric]


def project_table(rows, section, scope, prior, notes, start, end, term, owner_heading, *,
                  table_owner="", qualifiers=(), financial_owner=""):
    texts, numbers = _contracts(rows, section, scope, prior, end)
    n = _header_rows(rows)
    if not 0 < n < len(rows):
        return texts, numbers
    headers = [" / ".join(dict.fromkeys(r[c].text for r in rows[:n] if r[c].text))
               for c in range(len(rows[0]))]
    h = [compact(v) for v in headers]
    local = compact(" ".join(prior))
    caption = next((s for s in reversed(prior) if "단위" not in s), "")
    if re.search(r"예상|계획|전망|목표|추정", caption) and len(caption) <= 110:
        return texts, numbers
    labels = [s for s in prior if re.search(r"단위\s*[:：]", s) and len(s) <= 220]
    raw_unit = labels[-1] if len(labels) == 1 else ""
    units = _unit(raw_unit)
    if scope == "business_section":
        numbers.extend(_operating_day_ratios(rows[n:], headers, section, scope,
                                             table_owner, raw_unit, notes, start, end))
        numbers.extend(_regulatory_capital_ratio(rows[n:], headers, section, scope,
            table_owner, prior, raw_unit, qualifiers, start, end, term))
        from app.services.dart_bank_kpi_tables import bank_kpis
        numbers.extend(bank_kpis(rows[n:], headers, section, scope,
            financial_owner, prior, raw_unit, qualifiers, start, end))
    if scope == "business_section":
        basis = " ".join([*prior, *headers[:2], *notes])
        separate = re.search(r"별도(재무제표)?\s*기준|지배회사의 내용", basis)
        consolidated = re.search(r"연결\s*(매출|기준)|^연결$|(?:^|\s)연결\s*/", basis)
        if bool(separate) != bool(consolidated):
            scope = "separate" if separate else "consolidated"
    dates = _date_values(raw_unit)
    order_headers = any(re.search("수주잔고|이월수주잔액", s) for s in h)
    described_order = "수주잔고" in local and "기말잔고" in local
    first_col = {compact(row[0].text) for row in rows[n:]}
    revenue = (bool(re.search(r"(?:부문별|사업별|제품별|서비스별|품목별).{0,12}매출|매출.{0,5}세부내역", local))
               or ("서비스별영업현황" in local and "영업수익" in first_col))
    annual_neighbors = any(re.fullmatch(r"(?:20\d\d년도?\(?)?제\d+기\)?(?:/금액)?", s)
                           for s in h if not _current(s, term, start, end))
    for row in rows[n:]:
        row_label = row[0].text.strip("- ").strip()
        if not row_label or len(row_label) > 80 or re.search("합계|소계|총계", compact(row_label)):
            continue
        for c, cell in enumerate(row):
            header = h[c]
            raw = compact(cell.text)
            current = _current(header, term, start, end)
            if current and re.fullmatch(r"산출중|산정중|미확정|비공개", raw):
                text = f"{row_label} ({headers[c]}): {cell.text}"
                texts.append((72 + int("비율" in row_label), "pending", dict(section=section, scope=scope,
                              line=cell.line, classification="DISCLOSURE_LIMIT", excerpt=text, source_text=text)))
                continue
            val = _numeric(raw.rstrip("%％"))
            if val is None or cell in row[:c]:
                continue
            metric, subject, cell_unit, period, score = None, row_label, units, None, 0
            if scope in ("consolidated", "separate") and cell.context and units and units[0] in ("KRW","USD"):
                # Notes with only "당분기" may denote either 3 or 9 months.
                # Use the selected cell's explicit XBRL current duration context.
                current_basis = re.match(r"CFY(\d{4})dTQ([AQ])_", cell.context)
                dim = "_ConsolidatedMember_" if scope == "consolidated" else "_SeparateMember_"
                if (not current_basis or current_basis[1] != end[:4] or dim not in cell.context
                        or "보고부문" not in header or "전분기" in local or "전기" in local):
                    continue
                if cell.fact == "ifrs-full_Revenue" and compact(row_label) in ("매출액","수익","영업수익"):
                    metric = "business_revenue"
                elif cell.fact == "dart_OperatingIncomeLoss" and compact(row_label) in ("영업이익","영업손익","영업이익(손실)"):
                    metric = "business_operating_profit"
                else:
                    continue
                trace = headers[c].split(" / ")
                after = trace[trace.index("보고부문") + 1:] if "보고부문" in trace else []
                dims = [s for s in after if s not in ("3개월","누적")]
                if len(dims) != 1 or re.search(r"합계|조정|제거", dims[0]):
                    continue
                subject = dims[0]
                accumulated = current_basis[2] == "A"
                if ("누적" in trace and not accumulated) or ("3개월" in trace and accumulated):
                    continue
                period = _role("누적" if accumulated else "3개월", "", start, end, False)
                score = 54 + 2*accumulated + 1*(metric=="business_operating_profit") - 10*(scope=="separate")
            elif order_headers or described_order:
                if not units or units[0] not in ("KRW", "USD") or "금액" not in header or "수량" in header:
                    continue
                metric = next((m for token, m in _ORDER_METRICS if token in header), None)
                if "기납품액" in header and "금액" in header:
                    # This heading can also be lifetime deliveries. Admit the
                    # period flow only in an explicitly reconciled rollforward.
                    flows = {}
                    for j, dim in enumerate(h):
                        for label in ("이월수주잔액", "당기수주금액", "수주잔고"):
                            if label in dim and "금액" in dim and "수량" not in dim:
                                flows[label] = _numeric(row[j].text)
                    if len(flows) == 3 and all(v is not None for v in flows.values()):
                        if flows["이월수주잔액"] + flows["당기수주금액"] - val == flows["수주잔고"]:
                            metric = "delivered_orders"
                if described_order and not metric:
                    metric = "closing_backlog" if "기말" in header else "opening_backlog" if "기초" in header else None
                if not metric:
                    continue
                local_date = _date_values(header)
                anchor = start if metric == "opening_backlog" else end
                if (local_date and local_date != {anchor}) or (dates and dates != {end}) or not (local_date or dates):
                    continue
                if metric in ("opening_backlog", "closing_backlog"):
                    period = ("point_in_time", anchor, anchor)
                else:
                    period = ("report_to_date", start, end)
                parts = [r.text for j,r in enumerate(row) if h[j] in _SUBJECT_HEADERS and r.text
                         and "참조" not in r.text and len(r.text) <= 90]
                if not parts:
                    continue
                subject = " / ".join(dict.fromkeys(parts))
                if owner_heading and owner_heading not in subject:
                    subject = owner_heading + " / " + subject
                # Retain different economic roles for each disclosed entity before
                # selecting a long list containing only closing balances.
                score = 48 + 2*(scope == "separate")
            elif current:
                period = _role(header, local, start, end, annual_neighbors)
                if not period:
                    continue
                if compact(row_label) in _PRODUCT:
                    metric = _PRODUCT[compact(row_label)]
                    if metric == "utilization_rate":
                        if not raw.endswith(("%","％")):
                            continue
                        cell_unit = ("pct", 1)
                    elif not units or units[0] != "배치":
                        continue
                    score = 60
                elif revenue and row_label not in ("영업수익", "매출", "매출액"):
                    # In a multi-dimensional product/geography table, row[0]
                    # alone would misattribute domestic/export detail to a segment.
                    if any(not re.search(r"제\d+기|20\d\d년|당분기|당기", hdr) for hdr in h[1:c]):
                        continue
                    if "비중" in header and (re.search("[%％]", header + raw_unit + raw)):
                        metric, cell_unit = "business_revenue_share", ("pct", 1)
                    elif "금액" in header and units and units[0] in ("KRW","USD") and not raw.endswith(("%","％")):
                        metric = "business_revenue"
                    score = 54 + 4 * bool("누적" in local)
            if not metric or not period or not cell_unit or len(subject) > 140:
                continue
            if cell_unit[0] != "pct" and raw.endswith(("%","％")):
                continue
            if metric.endswith("_share") and not 0 <= val <= 100:
                continue
            extra = notes.copy()
            if metric in _PRODUCT.values():
                extra = [s for s in prior if "가동률" in s and len(s)<=220][:1] + extra
            obj = _number(metric, subject, val, cell_unit, raw_unit, period, cell,
                          headers[c], row_label if cell.context else subject, section, scope, extra[:2])
            numbers.append((score, (metric, subject, scope, period), obj))
    return texts, numbers


def reported_statement_cells(report, fields):
    """Read the standalone-quarter columns of the selected report's tagged income statement."""
    from xml.etree import ElementTree as ET
    from app.services.dart_business_report import _cover, _grid

    if report is None:
        return {}
    xml, source = report
    try:
        doc = xml.decode('utf-8-sig')
        year_start, report_end, _ = _cover(doc, source['corp_code'], source['report_code'])
    except (ValueError, UnicodeError):
        return {}
    matches = {key: [] for key in fields}
    groups = re.finditer(r'<TABLE-GROUP\s+ACLASS="\{XBRL\}IS_([CS])\d+"[^<>]*>.*?</TABLE-GROUP>', doc, re.S)
    for group_index, group in enumerate(groups):
        # Some filings contain non-XML narrative outside the XBRL statement.
        try:
            statement = ET.fromstring(group[0])
        except ET.ParseError:
            continue
        tables = statement.findall('TABLE')
        if len(tables) != 2:
            continue
        caption, amounts = tables
        labels = [''.join(node.itertext()).strip() for node in caption.findall('./TBODY/TR/TE')]
        units = [_unit(text) for text in labels if '단위' in text]
        header = amounts.find('THEAD')
        if len(units) != 1 or not units[0] or units[0][0] != 'KRW' or header is None:
            continue
        headers = _grid(ET.tostring(header, encoding='unicode'), 0, lambda _: 0)
        if len(headers) != 2:
            continue
        basis = 'CFS' if group[1] == 'C' else 'OFS'
        title = compact(statement.findtext('TITLE') or '')
        if not title.endswith('손익계산서') or ('연결' in title) != (basis == 'CFS'):
            continue
        for key, occurrence in fields.items():
            if (occurrence['rcept_no'] != source['receipt_no'] or occurrence['fs_div'] != basis
                    or occurrence['reprt_code'] != source['report_code'] or occurrence['currency'] != 'KRW'
                    or occurrence['amount_period_type'] != 'single_quarter'):
                continue
            prior = occurrence['amount_role'] == 'comparison'
            year = int(report_end[:4]) - prior
            end = str(year) + report_end[4:]
            start = str(int(year_start[:4]) - prior) + year_start[4:]
            source_labels = occurrence.get('source_labels') or {}
            term = compact(source_labels.get('frmtrm_q_nm' if prior else 'thstrm_nm') or '')
            periods = [text for text in labels if term and compact(text).startswith(term)
                       and [f'{y}-{int(m):02d}-{int(d):02d}' for y, m, d in _DATE.findall(text)] == [start, end]]
            columns = [i for i, (upper, lower) in enumerate(zip(*headers))
                       if compact(upper.text) == term and compact(lower.text) == '3개월']
            if len(periods) != 1 or len(columns) != 1:
                continue
            col = columns[0]
            # The dated statement header covers year-to-date. Its separate three-month
            # subcolumn ends on the same date and begins on the first day two months earlier.
            duration = _role(headers[1][col].text, '', start, end, ())
            if not duration or duration[1:] != (occurrence['amount_period_start'], occurrence['amount_period_end']):
                continue
            quarter = {'11013': 'FQ', '11012': 'H', '11014': 'TQ'}.get(source['report_code'])
            prefix = 'PFY' if prior else 'CFY'
            member = 'Consolidated' if basis == 'CFS' else 'Separate'
            context = (f'{prefix}{year}d{quarter}Q_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_'
                       f'ifrs-full_{member}Member')
            for i, row in enumerate(amounts.findall('./TBODY/TR')):
                if len(row) != len(headers[0]) or any(node.get('COLSPAN', '1') != '1'
                        or node.get('ROWSPAN', '1') != '1' for node in row):
                    continue
                cell = row[col]
                if (cell.tag != 'TE' or cell.get('ACODE') != occurrence['account_id']
                        or cell.get('ACONTEXT') != context or cell.get('ANEGATED') != 'N'):
                    continue
                text = ''.join(cell.itertext()).strip()
                matches[key].append(dict(
                    ticker=source['ticker'], corp_code=source['corp_code'], receipt=source['receipt_no'],
                    xml_sha256=source['xml_sha256'], zip_sha256=source['zip_sha256'],
                    table=statement.get('ACLASS'), statement_group_index=group_index,
                    row=i, column=col, account=cell.get('ACODE'),
                    context=context, fs_div=basis, period_header=periods[0], column_header='3개월',
                    unit=units[0][0], scale=units[0][1], raw_value=text,
                    period_start=duration[1], period_end=duration[2],
                    amount_role=occurrence['amount_role'], api_occurrence=occurrence['source_row_identity']))
    return {key: cells[0] for key, cells in matches.items() if len(cells) == 1}
