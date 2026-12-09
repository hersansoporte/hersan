# -*- coding: utf-8 -*-
from datetime import datetime, time, timedelta
import re
import pytz
from odoo import api, fields, models
from odoo.osv import expression
from odoo.tools.safe_eval import safe_eval

SPANISH_DAYS = [
    "Lunes", "Martes", "Mi\u00e9rcoles", "Jueves", "Viernes", "S\u00e1bado", "Domingo"
]


def _fmt_mins(total_mins):
    mins = max(0, int(round(total_mins or 0)))
    return "%02d:%02d" % (mins // 60, mins % 60)


def _format_extra_punch(e_in_str, e_out_str, raw_err_obs):
    detail = (raw_err_obs or "").strip()
    detail = re.sub(r"Sali[\u00f3o] temprano \([^)]+\)", "", detail, flags=re.IGNORECASE)
    detail = re.sub(r"\(ajustado a Entrada\)", "", detail, flags=re.IGNORECASE)
    detail = re.sub(r"\s+", " ", detail).strip(" :-|")

    if e_in_str == e_out_str:
        prefix = "Doble checada en reloj (%s)" % e_in_str
    else:
        prefix = "Checada adicional en reloj (%s - %s)" % (e_in_str, e_out_str)

    return "%s: %s" % (prefix, detail) if detail else prefix


class HikvisionWeeklyAttendanceWizard(models.TransientModel):
    _name = "hikvision.weekly.attendance.wizard"
    _description = "Asistente de Resumen Semanal de Asistencias por Empleado"

    reference_date = fields.Date(
        string="Fecha dentro de la semana",
        required=True,
        default=fields.Date.context_today,
        help="Selecciona cualquier d\u00eda de la semana; el reporte abarcar\u00e1 de Lunes a Viernes.",
    )
    date_from = fields.Date(string="Inicio (Lunes)", compute="_compute_week_range")
    date_to = fields.Date(string="Fin (Viernes)", compute="_compute_week_range")
    department_id = fields.Many2one("hr.department", string="Departamento (Opcional)")
    employee_ids = fields.Many2many(
        "hr.employee",
        string="Empleados",
        help="D\u00e9jalo vac\u00edo para generar el resumen de todos los empleados activos.",
    )

    @api.depends("reference_date")
    def _compute_week_range(self):
        for rec in self:
            ref = rec.reference_date or fields.Date.context_today(rec)
            monday = ref - timedelta(days=ref.weekday())
            rec.date_from = monday
            rec.date_to = monday + timedelta(days=4)

    def action_print_weekly_report(self):
        self.ensure_one()
        data = {
            "date_from": fields.Date.to_string(self.date_from),
            "date_to": fields.Date.to_string(self.date_to),
            "department_id": self.department_id.id if self.department_id else False,
            "employee_ids": self.employee_ids.ids,
        }
        return self.env.ref(
            "hikvision_odoo_integration.action_report_weekly_employee_attendance"
        ).report_action([], data=data)


class ReportWeeklyEmployeeAttendance(models.AbstractModel):
    _name = "report.hikvision_odoo_integration.report_weekly_attendance_doc"
    _description = "Parser Resumen Semanal de Asistencia por Empleado"

    def _to_local(self, dt_utc, tz):
        if not dt_utc:
            return False
        return pytz.UTC.localize(dt_utc).astimezone(tz)

    def _get_emp_code(self, emp):
        for fname in ("hikvision_employee_id", "barcode", "pin", "identification_id"):
            if fname in emp._fields and getattr(emp, fname):
                return str(getattr(emp, fname))
        return str(emp.id)

    def _get_gestion_domain(self, company):
        action = self.env.ref("hr_attendance.hr_attendance_action", raise_if_not_found=False)
        if action and action.domain:
            try:
                eval_ctx = {
                    "uid": self.env.uid,
                    "user": self.env.user,
                    "company_id": company.id,
                    "company_ids": self.env.companies.ids,
                    "context_today": fields.Date.context_today,
                }
                act_domain = safe_eval(action.domain, eval_ctx)
                if isinstance(act_domain, list):
                    return act_domain
            except Exception:
                return []
        return []

    def _att_priority(self, att):
        has_breaks = int(bool(
            getattr(att, "almuerzo_out", False)
            or getattr(att, "almuerzo_in", False)
            or getattr(att, "comida_out", False)
            or getattr(att, "comida_in", False)
        ))
        is_open = int(not bool(att.check_out))
        worked = att.worked_hours or 0.0
        return (has_breaks, is_open, worked)

    @api.model
    def _get_report_values(self, docids, data=None):
        data = data or {}
        Attendance = self.env["hr.attendance"]
        Employee = self.env["hr.employee"]
        company = self.env.company
        default_tz_name = company.partner_id.tz or self.env.user.tz or "America/Mexico_City"
        gestion_domain = self._get_gestion_domain(company)
        sheets = []

        if data.get("date_from") and data.get("date_to"):
            date_from = fields.Date.from_string(data["date_from"])
            date_to = fields.Date.from_string(data["date_to"])
            emp_domain = [("company_id", "=", company.id), ("active", "=", True)]
            if data.get("department_id"):
                emp_domain.append(("department_id", "=", data["department_id"]))
            if data.get("employee_ids"):
                emp_domain.append(("id", "in", data["employee_ids"]))
            employees = Employee.search(emp_domain, order="department_id, name")
            for emp in employees:
                sheets.append(
                    self._build_sheet(emp, date_from, date_to, company, default_tz_name, Attendance, gestion_domain)
                )
        else:
            atts = Attendance.browse(docids).filtered(lambda a: a.employee_id and a.check_in)
            buckets = {}
            for att in atts:
                tz = pytz.timezone(att.employee_id.tz or default_tz_name)
                local_d = self._to_local(att.check_in, tz).date()
                monday = local_d - timedelta(days=local_d.weekday())
                buckets[(att.employee_id.id, monday)] = att.employee_id.name or ""
            for (emp_id, monday), _name in sorted(buckets.items(), key=lambda x: (x[0][1], x[1])):
                emp = Employee.browse(emp_id)
                sheets.append(
                    self._build_sheet(
                        emp, monday, monday + timedelta(days=4), emp.company_id or company, default_tz_name, Attendance, gestion_domain
                    )
                )

        return {
            "doc_ids": docids,
            "doc_model": "hr.attendance",
            "company": company,
            "sheets": sheets,
            "generated_at": fields.Datetime.context_timestamp(
                self.with_context(tz=default_tz_name), fields.Datetime.now()
            ).strftime("%d/%m/%Y %H:%M"),
        }

    def _build_sheet(self, emp, date_from, date_to, company, default_tz_name, Attendance, gestion_domain):
        tz = pytz.timezone(emp.tz or default_tz_name)
        start_utc = tz.localize(datetime.combine(date_from, time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
        end_utc = tz.localize(datetime.combine(date_to + timedelta(days=1), time.min)).astimezone(pytz.UTC).replace(tzinfo=None)

        search_domain = expression.AND([
            gestion_domain,
            [
                ("employee_id", "=", emp.id),
                ("check_in", ">=", start_utc),
                ("check_in", "<", end_utc),
            ],
        ])
        week_atts = Attendance.search(search_domain, order="check_in asc")

        atts_by_day = {}
        for att in week_atts:
            d = self._to_local(att.check_in, tz).date()
            atts_by_day.setdefault(d, []).append(att)

        cal = emp.resource_calendar_id

        rows = []
        total_worked_mins = 0
        total_break_mins = 0
        days_worked = 0
        incident_count = 0

        for offset in range(5):
            cur_date = date_from + timedelta(days=offset)
            day_name = SPANISH_DAYS[cur_date.weekday()]
            day_atts = atts_by_day.get(cur_date, [])

            if not day_atts:
                rows.append({
                    "date_str": cur_date.strftime("%d/%m/%Y"),
                    "day_name": day_name,
                    "has_record": False,
                    "check_in": "-",
                    "alm_out": False,
                    "alm_in": False,
                    "has_alm": False,
                    "com_out": False,
                    "com_in": False,
                    "has_com": False,
                    "check_out": False,
                    "is_open": False,
                    "break_str": "00:00",
                    "worked_str": "00:00",
                    "total_str": "00:00",
                    "obs_text": "Sin registro de asistencia",
                    "obs_type": "empty",
                })
                continue

            days_worked += 1
            att = max(day_atts, key=self._att_priority)
            extra_atts = [a for a in day_atts if a.id != att.id]

            loc_in = self._to_local(att.check_in, tz)
            loc_out = self._to_local(att.check_out, tz) if att.check_out else None

            alm_out = self._to_local(getattr(att, "almuerzo_out", False), tz)
            alm_in = self._to_local(getattr(att, "almuerzo_in", False), tz)
            com_out = self._to_local(getattr(att, "comida_out", False), tz)
            com_in = self._to_local(getattr(att, "comida_in", False), tz)

            alm_mins = int(round((alm_in - alm_out).total_seconds() / 60.0)) if (alm_out and alm_in and alm_in > alm_out) else 0
            com_mins = int(round((com_in - com_out).total_seconds() / 60.0)) if (com_out and com_in and com_in > com_out) else 0
            break_mins = alm_mins + com_mins
            work_mins = int(round((att.worked_hours or 0.0) * 60.0))
            gross_mins = break_mins + work_mins

            total_break_mins += break_mins
            total_worked_mins += work_mins

            obs_parts = []
            raw_obs = (getattr(att, "observaciones", "") or "").strip()
            if raw_obs:
                obs_parts.append(raw_obs)

            for err in extra_atts:
                e_in = self._to_local(err.check_in, tz).strftime("%H:%M")
                e_out = self._to_local(err.check_out, tz).strftime("%H:%M") if err.check_out else "En turno"
                obs_parts.append(
                    _format_extra_punch(e_in, e_out, getattr(err, "observaciones", ""))
                )

            if obs_parts:
                obs_text = " | ".join(obs_parts)
                obs_type = "incident"
                incident_count += 1
            else:
                obs_text = "Sin incidencias"
                obs_type = "ok"

            rows.append({
                "date_str": cur_date.strftime("%d/%m/%Y"),
                "day_name": day_name,
                "has_record": True,
                "check_in": loc_in.strftime("%H:%M"),
                "alm_out": alm_out.strftime("%H:%M") if alm_out else "--:--",
                "alm_in": alm_in.strftime("%H:%M") if alm_in else "--:--",
                "has_alm": bool(alm_out or alm_in),
                "com_out": com_out.strftime("%H:%M") if com_out else "--:--",
                "com_in": com_in.strftime("%H:%M") if com_in else "--:--",
                "has_com": bool(com_out or com_in),
                "check_out": loc_out.strftime("%H:%M") if loc_out else False,
                "is_open": not bool(loc_out),
                "break_str": _fmt_mins(break_mins),
                "worked_str": _fmt_mins(work_mins),
                "total_str": _fmt_mins(gross_mins),
                "obs_text": obs_text,
                "obs_type": obs_type,
            })

        return {
            "employee": emp,
            "company": company,
            "emp_code": self._get_emp_code(emp),
            "department": emp.department_id.name or "Sin departamento",
            "schedule": cal.name if cal else "Est\u00e1ndar",
            "week_number": date_from.isocalendar()[1],
            "date_from_str": date_from.strftime("%d/%m/%Y"),
            "date_to_str": date_to.strftime("%d/%m/%Y"),
            "rows": rows,
            "days_worked": days_worked,
            "incident_count": incident_count,
            "total_break_str": _fmt_mins(total_break_mins),
            "total_worked_str": _fmt_mins(total_worked_mins),
            "total_gross_str": _fmt_mins(total_break_mins + total_worked_mins),
        }
