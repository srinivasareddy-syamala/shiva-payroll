import calendar
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from urllib.parse import quote

from flask import Blueprint, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from .. import db
from ..models import Employee, SalaryPayment, Setting
from ..payroll import calculate, da_entries, da_entries_range
from ..pdf import salary_slip_pdf
from ..utils import can_change, days, inr, money, month_bounds, parse_month, to_dec, today

bp = Blueprint("salary", __name__, url_prefix="/salary")


def _period_from_request():
    """Salary period: ?range=this_week|last_week|this_month|last_month|custom&from&to,
    or the older ?month=YYYY-MM (whole month). Default: this month."""
    from ..utils import parse_range
    vals = request.values
    if vals.get("period_start") and vals.get("period_end"):
        try:
            s_ = datetime.strptime(vals["period_start"], "%Y-%m-%d").date()
            e_ = datetime.strptime(vals["period_end"], "%Y-%m-%d").date()
            return parse_range({"range": "custom", "from": s_.isoformat(), "to": e_.isoformat()})
        except ValueError:
            pass
    if vals.get("month") and not vals.get("range"):
        y, m = parse_month(vals.get("month"))
        s_, e_, _ = month_bounds(y, m)
        return parse_range({"range": "custom", "from": s_.isoformat(), "to": e_.isoformat()})
    return parse_range(vals, default="this_month")


def _run_url(rng, **extra):
    return url_for("salary.run", range="custom", **{"from": rng["start"].isoformat(), "to": rng["end"].isoformat()}, **extra)


@bp.route("/", methods=["GET", "POST"])
@login_required
def run():
    from ..payroll import calculate_period
    rng = _period_from_request()
    start, end = rng["start"], rng["end"]
    employees = Employee.query.filter_by(active=True).order_by(Employee.emp_type, Employee.name).all()

    if request.method == "POST":
        selected = set(request.form.getlist("pay"))
        saved = skipped = overlapped = 0
        for emp in employees:
            if str(emp.id) not in selected:
                continue
            c = calculate_period(emp, start, end)
            if c["overlap"]:
                overlapped += 1
                continue  # already paid for some of these dates
            if c["existing"] and not can_change(c["existing"].paid_on):
                skipped += 1
                continue  # supervisors cannot change salary saved on an earlier day
            bonus = max(to_dec(request.form.get(f"bonus_{emp.id}")), 0)
            adv = to_dec(request.form.get(f"adv_{emp.id}"))
            other = max(to_dec(request.form.get(f"other_{emp.id}")), 0)
            adv = max(Decimal("0"), min(adv, c["advance_outstanding"]))  # never recover more than owed
            net = money(c["earned"] + c["ot_amount"] + c["da_amount"] + bonus - adv - other)
            paid_on = request.form.get("paid_on") if current_user.is_owner else None

            p = c["existing"] or SalaryPayment(employee_id=emp.id, period_start=start, period_end=end)
            p.period_start, p.period_end = start, end
            p.year, p.month = end.year, end.month
            p.days_in_month = c["days_in_month"]
            p.paid_days = c["paid_days"]
            p.ot_hours = c["ot_hours"]
            p.rate = emp.rate
            p.pay_type = emp.pay_type
            p.earned = c["earned"]
            p.ot_amount = c["ot_amount"]
            p.da_amount = c["da_amount"]
            p.bonus = bonus
            p.advance_deducted = adv
            p.other_deductions = other
            p.net_paid = net
            p.payment_mode = request.form.get(f"mode_{emp.id}", "Cash")
            p.paid_on = datetime.strptime(paid_on, "%Y-%m-%d").date() if paid_on else today()
            p.remarks = request.form.get(f"remarks_{emp.id}", "").strip() or None
            db.session.add(p)
            saved += 1
        db.session.commit()
        flash(f"Salary saved for {saved} employee{'s' if saved != 1 else ''} ({rng['label']})", "success" if saved else "error")
        if skipped:
            flash(f"{skipped} salary entr{'y' if skipped == 1 else 'ies'} saved on an earlier day {'was' if skipped == 1 else 'were'} not changed (only the owner can change it)", "error")
        if overlapped:
            flash(f"{overlapped} employee{'s were' if overlapped != 1 else ' was'} not paid: already paid for some of these dates", "error")
        return redirect(_run_url(rng))

    emp_type, q, status = request.args.get("type", ""), request.args.get("q", "").strip(), request.args.get("status", "")
    shown = [e for e in employees if (emp_type not in ("Driver", "Worker") or e.emp_type == emp_type)
             and (not q or q.lower() in e.name.lower())]
    rows = [(emp, calculate_period(emp, start, end)) for emp in shown]
    if status == "unpaid":
        rows = [r for r in rows if not r[1]["existing"] and not r[1]["overlap"]]
    elif status == "paid":
        rows = [r for r in rows if r[1]["existing"]]
    elif status == "changed":
        rows = [r for r in rows if r[1]["stale"]]
    counts = {"total": len(rows), "paid": sum(1 for r in rows if r[1]["existing"]),
              "changed": sum(1 for r in rows if r[1]["stale"]),
              "overlap": sum(1 for r in rows if r[1]["overlap"])}
    unpaid = [c for _, c in rows if not c["existing"] and not c["overlap"]]
    summary = {
        "paid_days": sum((c["paid_days"] for _, c in rows), Decimal(0)),
        "gross": sum((c["gross"] for _, c in rows), Decimal(0)),
        "da": sum((c["da_amount"] for _, c in rows), Decimal(0)),
        "outstanding": sum(((c["existing"].advance_balance_after if c["existing"] else c["advance_outstanding"])
                            for _, c in rows), Decimal(0)),
        "advance_taken": sum((c["advance_taken"] for _, c in rows), Decimal(0)),
        "advance_taken_count": sum(c["advance_taken_count"] for _, c in rows),
        "advance_takers": sum(1 for _, c in rows if c["advance_taken_count"]),
        "unpaid_count": len(unpaid),
        "unpaid_gross": sum((c["gross"] for c in unpaid), Decimal(0)),
        "unpaid_recovery": sum((c["suggested_advance"] for c in unpaid), Decimal(0)),
        "already_paid": sum((c["existing"].net_paid for _, c in rows if c["existing"]), Decimal(0)),
    }
    summary["net_to_pay"] = summary["unpaid_gross"] - summary["unpaid_recovery"]
    # balance BEFORE this period's salary (paid rows: what was due before their recovery)
    summary["balance_before"] = sum(((c["existing"].advance_due if c["existing"] else c["advance_outstanding"])
                                     for _, c in rows), Decimal(0))
    summary["already_recovered"] = sum((c["existing"].advance_deducted for _, c in rows if c["existing"]), Decimal(0))
    summary["older_balance"] = summary["balance_before"] - summary["advance_taken"]
    summary["carry_forward"] = sum(((c["existing"].advance_balance_after if c["existing"]
                                     else c["advance_outstanding"] - c["suggested_advance"]) for _, c in rows), Decimal(0))
    summary["capped"] = sum(1 for _, c in rows if not c["existing"] and c["advance_outstanding"] > c["gross"])
    return render_template("salary/run.html", rows=rows, rng=rng, today=today(),
                           month_value=f"{end.year:04d}-{end.month:02d}",
                           emp_type=emp_type, q=q, status=status, counts=counts, summary=summary)


TOTAL_KEYS = ("earned", "ot_amount", "da_amount", "bonus", "advance_deducted", "other_deductions", "net_paid")


def _month_payments(year, month):
    return SalaryPayment.query.filter_by(year=year, month=month).join(Employee) \
        .order_by(Employee.emp_type, Employee.name).all()


def _register_data(args):
    year, month = parse_month(args.get("month"))
    start, _, _ = month_bounds(year, month)
    payments = _month_payments(year, month)
    emp_type, q, mode = args.get("type", ""), args.get("q", "").strip(), args.get("mode", "")
    if emp_type in ("Driver", "Worker"):
        payments = [p for p in payments if p.employee.emp_type == emp_type]
    if q:
        payments = [p for p in payments if q.lower() in p.employee.name.lower()]
    if mode in ("Cash", "UPI", "Bank"):
        payments = [p for p in payments if p.payment_mode == mode]
    totals = {k: sum((getattr(p, k) for p in payments), Decimal("0")) for k in TOTAL_KEYS}
    from ..models import Advance
    s_, e_, _ = month_bounds(year, month)
    advq = Advance.query.join(Employee).filter(Advance.date.between(s_, e_))
    if emp_type in ("Driver", "Worker"):
        advq = advq.filter(Employee.emp_type == emp_type)
    if q:
        advq = advq.filter(Employee.name.ilike(f"%{q}%"))
    totals["advances_given"] = sum((a.amount for a in advq.all()), Decimal("0"))
    emps = Employee.query
    if emp_type in ("Driver", "Worker"):
        emps = emps.filter_by(emp_type=emp_type)
    if q:
        emps = emps.filter(Employee.name.ilike(f"%{q}%"))
    totals["outstanding"] = sum((e.advance_outstanding() for e in emps.all()), Decimal("0"))
    return dict(payments=payments, totals=totals, month_value=f"{year:04d}-{month:02d}",
                month_label=start.strftime("%B %Y"), emp_type=emp_type, q=q, mode=mode)


@bp.route("/register")
@login_required
def register():
    return render_template("salary/register.html", **_register_data(request.args))


@bp.route("/register.pdf")
@login_required
def register_pdf():
    from ..report_pdf import build_report_pdf, money as m, pdf_response, report_meta
    d = _register_data(request.args)
    t = d["totals"]
    flt = [f for f in (d["emp_type"] and f"Type: {d['emp_type']}", d["mode"] and f"Mode: {d['mode']}",
                       d["q"] and f"Name: {d['q']}") if f]
    rows = [[p.employee.name + f" ({p.employee.emp_type})", p.period_label, days(p.paid_days), m(p.earned), m(p.ot_amount),
             m(p.da_amount), m(p.bonus), m(p.advance_deducted), m(p.other_deductions), m(p.net_paid), p.payment_mode,
             p.paid_on.strftime("%d-%m-%Y") if p.paid_on else ""] for p in d["payments"]]
    total = ["Total", "", "", m(t["earned"]), m(t["ot_amount"]), m(t["da_amount"]), m(t["bonus"]),
             m(t["advance_deducted"]), m(t["other_deductions"]), m(t["net_paid"]), "", ""]
    gross = t["earned"] + t["ot_amount"] + t["da_amount"] + t["bonus"]
    pdf = build_report_pdf(**report_meta(), title="Salary register", period=d["month_label"], filters=flt,
        tiles=[("Net salary paid", m(t["net_paid"]), f"{len(d['payments'])} salaries", True),
               ("Gross earned", m(gross), None, False),
               ("Advance recovered", m(t["advance_deducted"]), None, False),
               ("Advances given this month", m(t["advances_given"]), None, False),
               ("Outstanding now", m(t["outstanding"]), None, False)],
        sections=[{"heading": "Salaries", "headers": ["Employee", "Period", "Days", "Earned", "OT", "DA", "Bonus",
                   "Advance ded.", "Other ded.", "Net paid", "Mode", "Paid on"],
                   "widths": [20, 15, 5, 9, 7, 7, 7, 9, 8, 9, 6, 8], "right": {2, 3, 4, 5, 6, 7, 8, 9},
                   "rows": rows, "total": total if rows else None, "empty": "No salary saved for this month."}])
    return pdf_response(pdf, f"salary_register_{d['month_value']}.pdf")


@bp.route("/register.xlsx")
@login_required
def register_excel():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    year, month = parse_month(request.args.get("month"))
    payments = _month_payments(year, month)
    wb = Workbook()
    ws = wb.active
    ws.title = f"{year}-{month:02d}"
    headers = ["Name", "Type", "Pay type", "Rate", "Paid days", "OT hrs", "Earned", "OT amt", "DA",
               "Bonus", "Advance ded.", "Other ded.", "Net paid", "Mode", "Paid on"]
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1E3A8A")
    for p in payments:
        ws.append([p.employee.name, p.employee.emp_type, p.pay_type, float(p.rate), float(p.paid_days),
                   float(p.ot_hours), float(p.earned), float(p.ot_amount), float(p.da_amount), float(p.bonus),
                   float(p.advance_deducted), float(p.other_deductions), float(p.net_paid),
                   p.payment_mode, p.paid_on.strftime("%d-%m-%Y") if p.paid_on else ""])
    n = len(payments) + 1
    ws.append(["TOTAL", "", "", "", "", ""] + [f"=SUM({col}2:{col}{n})" for col in "GHIJKLM"] + ["", ""])
    for c in ws[n + 1]:
        c.font = Font(bold=True)
    for col, w in zip("ABCDEFGHIJKLMNO", [24, 10, 10, 10, 10, 8, 12, 10, 10, 10, 12, 10, 12, 8, 12]):
        ws.column_dimensions[col].width = w
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"salary_register_{year}_{month:02d}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def _slip_filename(p):
    safe = "".join(ch for ch in p.employee.name if ch.isalnum() or ch in " _-").strip().replace(" ", "_")
    per = f"{calendar.month_abbr[p.month]}_{p.year}" if p.is_full_month else f"{p.start:%d%b}-{p.end:%d%b%Y}"
    return f"Salary_Slip_{safe}_{per}.pdf"


@bp.route("/slip/<int:payment_id>.pdf")
@login_required
def slip(payment_id):
    p = db.get_or_404(SalaryPayment, payment_id)
    pdf = salary_slip_pdf(p, Setting.get_all(), da_entries_range(p.employee, p.start, p.end))
    return send_file(BytesIO(pdf), mimetype="application/pdf", download_name=_slip_filename(p),
                     as_attachment=request.args.get("download") == "1")


def whatsapp_text(p, st):
    emp = p.employee
    lines = [
        f"*{st['company_name']}*",
        f"*Salary Slip — {p.period_label}*",
        "",
        f"Name: {emp.name} ({emp.emp_type})",
        f"Paid days: {days(p.paid_days)} / {p.days_in_month}",
        "",
        f"Basic earned: {inr(p.earned)}",
    ]
    if p.ot_amount:
        lines.append(f"Overtime ({days(p.ot_hours)} h): {inr(p.ot_amount)}")
    if p.da_amount:
        lines.append(f"Day allowance (DA): {inr(p.da_amount)}")
        for a in da_entries_range(emp, p.start, p.end):
            lines.append(f"   • {a.date.strftime('%d %b')}: {inr(a.da_amount)}" + (f" — {a.remarks}" if a.remarks else ""))
    if p.bonus:
        lines.append(f"Bonus: {inr(p.bonus)}")
    lines.append(f"*Gross: {inr(p.gross)}*")
    if p.advance_deducted:
        lines.append(f"Advance recovered: −{inr(p.advance_deducted)}")
    if p.other_deductions:
        lines.append(f"Other deductions: −{inr(p.other_deductions)}")
    lines += [
        "",
        f"*NET PAID: {inr(p.net_paid)}* ({p.payment_mode}, {p.paid_on.strftime('%d-%m-%Y') if p.paid_on else ''})",
        f"Advance balance remaining: {inr(p.advance_balance_after)}",
    ]
    if st.get("slip_note"):
        lines += ["", st["slip_note"]]
    return "\n".join(lines)


@bp.route("/<int:payment_id>/share")
@login_required
def share(payment_id):
    p = db.get_or_404(SalaryPayment, payment_id)
    st = Setting.get_all()
    text = whatsapp_text(p, st)
    number = p.employee.whatsapp_number
    wa_url = f"https://wa.me/{number}?text={quote(text)}" if number else f"https://wa.me/?text={quote(text)}"
    return render_template("salary/share.html", p=p, text=text, number=number, wa_url=wa_url,
                           filename=_slip_filename(p), back=request.referrer)


@bp.route("/<int:payment_id>/delete", methods=["POST"])
@login_required
def delete(payment_id):
    p = db.get_or_404(SalaryPayment, payment_id)
    if not can_change(p.paid_on):
        flash("Supervisors can delete only salary saved today", "error")
        return redirect(request.referrer or url_for("salary.run"))
    back = url_for("salary.run", range="custom", **{"from": p.start.isoformat(), "to": p.end.isoformat()})
    db.session.delete(p)
    db.session.commit()
    flash("Salary entry removed — advance recovery reversed", "success")
    return redirect(request.referrer or back)


def _report_data(args):
    """Salaries (by paid-on date) + advances (by advance date) in a date range, per employee."""
    from ..models import Advance
    from ..utils import parse_range
    rng = parse_range(args, default="this_month")
    emp_id = args.get("employee", type=int)
    emp_type, mode, q = args.get("type", ""), args.get("mode", ""), args.get("q", "").strip()

    def emp_ok(e):
        return ((not emp_id or e.id == emp_id) and (emp_type not in ("Driver", "Worker") or e.emp_type == emp_type)
                and (not q or q.lower() in e.name.lower()))

    pays = [p for p in SalaryPayment.query.filter(SalaryPayment.paid_on.between(rng["start"], rng["end"]))
            .order_by(SalaryPayment.paid_on.desc(), SalaryPayment.id.desc()).all()
            if emp_ok(p.employee) and (mode not in ("Cash", "UPI", "Bank") or p.payment_mode == mode)]
    advs = [a for a in Advance.query.filter(Advance.date.between(rng["start"], rng["end"]))
            .order_by(Advance.date.desc()).all()
            if emp_ok(a.employee) and (mode not in ("Cash", "UPI", "Bank") or a.mode == mode)]

    per = {}
    def row(e):
        return per.setdefault(e.id, {"emp": e, "months": [], "gross": Decimal(0), "recovered": Decimal(0),
                                     "other": Decimal(0), "net": Decimal(0), "advances": Decimal(0), "adv_count": 0})
    for p in pays:
        r = row(p.employee)
        r["months"].append(p.period_label)
        r["gross"] += p.gross; r["recovered"] += p.advance_deducted
        r["other"] += p.other_deductions; r["net"] += p.net_paid
    for a in advs:
        r = row(a.employee); r["advances"] += a.amount; r["adv_count"] += 1
    emps = [e for e in Employee.query.order_by(Employee.name).all() if emp_ok(e)]
    outstanding = {e.id: e.advance_outstanding() for e in emps}
    for e in emps:
        if outstanding[e.id] and e.id not in per:
            row(e)
    rows = sorted(per.values(), key=lambda r: r["emp"].name)
    for r in rows:
        r["outstanding"] = outstanding.get(r["emp"].id, Decimal(0))
        r["cash_out"] = r["net"] + r["advances"]
    tot = {k: sum((r[k] for r in rows), Decimal(0)) for k in ("gross", "recovered", "other", "net", "advances", "outstanding", "cash_out")}
    tot["salary_count"] = len(pays); tot["adv_count"] = len(advs)
    tot["by_mode"] = {}
    for p in pays:
        tot["by_mode"][p.payment_mode] = tot["by_mode"].get(p.payment_mode, Decimal(0)) + p.net_paid
    for a in advs:
        tot["by_mode"][a.mode] = tot["by_mode"].get(a.mode, Decimal(0)) + a.amount
    return {"rng": rng, "pays": pays, "advs": advs, "rows": rows, "tot": tot,
            "emp_id": emp_id, "emp_type": emp_type, "mode": mode, "q": q}


@bp.route("/report")
@login_required
def report():
    d = _report_data(request.args)
    employees = Employee.query.order_by(Employee.name).all()
    return render_template("salary/report.html", employees=employees, **d)


@bp.route("/report.pdf")
@login_required
def report_pdf():
    from ..report_pdf import build_report_pdf, money as m, pdf_response, report_meta
    d = _report_data(request.args)
    t, rng = d["tot"], d["rng"]
    flt = []
    if d["emp_id"]:
        e = db.session.get(Employee, d["emp_id"]); flt.append(f"Employee: {e.name if e else d['emp_id']}")
    flt += [f for f in (d["emp_type"] and f"Type: {d['emp_type']}", d["mode"] and f"Mode: {d['mode']}",
                        d["q"] and f"Name: {d['q']}") if f]
    by_mode = " · ".join(f"{k}: {m(v)}" for k, v in sorted(t["by_mode"].items()))
    rows = [[r["emp"].name, r["emp"].emp_type, ", ".join(r["months"]) or "—", m(r["gross"]) if r["gross"] else "",
             m(r["recovered"]) if r["recovered"] else "", m(r["net"]) if r["net"] else "",
             m(r["advances"]) if r["advances"] else "", m(r["cash_out"]), m(r["outstanding"]) if r["outstanding"] else ""]
            for r in d["rows"]]
    red = {i for i, r in enumerate(d["rows"]) if r["outstanding"] > 0}
    pays = [[p.paid_on.strftime("%d %b %Y") if p.paid_on else "", p.employee.name, p.period_label, days(p.paid_days),
             m(p.gross), m(p.advance_deducted), m(p.other_deductions), m(p.net_paid), p.payment_mode] for p in d["pays"]]
    advs = [[a.date.strftime("%d %b %Y"), a.employee.name, a.employee.emp_type, m(a.amount), a.mode, a.reason or ""]
            for a in d["advs"]]
    pdf = build_report_pdf(**report_meta(), title="Salary & advances report", period=rng["label"], filters=flt,
        tiles=[("Salary paid (net)", m(t["net"]), f"{t['salary_count']} payment{'s' if t['salary_count'] != 1 else ''}", True),
               ("Advances given", m(t["advances"]), f"{t['adv_count']} entries", False),
               ("Advance recovered", m(t["recovered"]), "from salaries", False),
               ("Total cash paid out", m(t["cash_out"]), "salary + advances", False),
               ("Outstanding now", m(t["outstanding"]), "advance still to recover", False)],
        notes=["Salaries are counted by the date they were paid; advances by the date they were given."
               + (f" Paid by mode — {by_mode}." if by_mode else ""),
               "Rows tinted red still have an advance balance to recover."] if rows else None,
        sections=[
            {"heading": "By employee", "headers": ["Employee", "Type", "Salary for", "Gross", "Adv. recovered",
             "Net salary", "Advances given", "Cash paid", "Outstanding"], "widths": [18, 7, 18, 9, 10, 10, 10, 10, 10],
             "right": {3, 4, 5, 6, 7, 8}, "rows": rows, "red_rows": red,
             "total": ["Total", "", "", m(t["gross"]), m(t["recovered"]), m(t["net"]), m(t["advances"]),
                       m(t["cash_out"]), m(t["outstanding"])] if rows else None, "empty": "Nothing in this range."},
            {"heading": "Salary payments", "headers": ["Paid on", "Employee", "Period", "Days", "Gross", "Adv. recovered",
             "Other ded.", "Net paid", "Mode"], "widths": [10, 18, 17, 6, 10, 11, 9, 10, 7], "right": {3, 4, 5, 6, 7},
             "rows": pays, "empty": "No salary paid in this range."},
            {"heading": "Advances given", "headers": ["Date", "Employee", "Type", "Amount", "Mode", "Reason"],
             "widths": [12, 22, 9, 11, 8, 38], "right": {3}, "rows": advs,
             "total": ["Total", "", "", m(t["advances"]), "", ""] if advs else None,
             "empty": "No advances in this range."}])
    return pdf_response(pdf, f"salary_advances_{rng['start']}_{rng['end']}.pdf")


@bp.route("/report.xlsx")
@login_required
def report_excel():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    d = _report_data(request.args)
    wb = Workbook()
    head_fill = PatternFill("solid", fgColor="1E3A8A")

    def header(ws, cols):
        ws.append(cols)
        for c in ws[ws.max_row]:
            c.font = Font(bold=True, color="FFFFFF"); c.fill = head_fill

    ws = wb.active; ws.title = "Summary"
    ws.append([f"Salary & advances — {d['rng']['label']}"]); ws["A1"].font = Font(bold=True, size=13)
    header(ws, ["Employee", "Type", "Salary months", "Gross", "Advance recovered", "Other ded.", "Net salary paid",
                "Advances given", "Total cash paid", "Outstanding now"])
    for r in d["rows"]:
        ws.append([r["emp"].name, r["emp"].emp_type, ", ".join(r["months"]), float(r["gross"]), float(r["recovered"]),
                   float(r["other"]), float(r["net"]), float(r["advances"]), float(r["cash_out"]), float(r["outstanding"])])
    t = d["tot"]
    ws.append(["TOTAL", "", "", float(t["gross"]), float(t["recovered"]), float(t["other"]), float(t["net"]),
               float(t["advances"]), float(t["cash_out"]), float(t["outstanding"])])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for col, w in zip("ABCDEFGHIJ", [22, 9, 20, 12, 14, 10, 14, 13, 14, 14]):
        ws.column_dimensions[col].width = w

    ws2 = wb.create_sheet("Salaries")
    header(ws2, ["Paid on", "Employee", "Period", "Paid days", "Gross", "Advance recovered", "Other ded.", "Net paid", "Mode"])
    for p in d["pays"]:
        ws2.append([p.paid_on.strftime("%d-%m-%Y") if p.paid_on else "", p.employee.name,
                    p.period_label, float(p.paid_days), float(p.gross),
                    float(p.advance_deducted), float(p.other_deductions), float(p.net_paid), p.payment_mode])
    ws3 = wb.create_sheet("Advances")
    header(ws3, ["Date", "Employee", "Amount", "Mode", "Reason"])
    for a in d["advs"]:
        ws3.append([a.date.strftime("%d-%m-%Y"), a.employee.name, float(a.amount), a.mode, a.reason or ""])
    buf = BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=f"salary_advances_{d['rng']['start']}_{d['rng']['end']}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
