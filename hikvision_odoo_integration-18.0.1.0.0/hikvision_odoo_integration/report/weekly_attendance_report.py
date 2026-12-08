from datetime import datetime, time, timedelta
import pytz
from odoo import api, fields, models

SPANISH_DAYS = [
    "Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"
]


class HikvisionWeeklyAttendanceWizard(models.TransientModel):
    _name = "hikvision.weekly.attendance.wizard"
    _description = "Asistente de Resumen Semanal de Asistencias por Empleado"

    reference_date = fields.Date(
        string="Fecha dentro de la semana",
        required=True,
        default=fields.Date.context_today,
        help="Selecciona cualquier día de la semana; el reporte cubrirá automáticamente de Lunes a Domingo.",
    )
    date_from = fields.Date(string="Inicio (Lunes)", compute="_compute_week_range")
    date_to = fields.Date(string="Fin (Domingo)", compute="_compute_week_range")
    company_id = fields.Many2one(
        "res.company",
        string="Empresa",
        required=True,
        default=lambda self: self.env.company,
    )
    department_id = fields.Many2one("hr.department", string="Departamento (Opcional)")
    employee_ids = fields.Many2many(
        "hr.employee",
        string="Empleados",
        domain="[('company_id', '=', company_id)]",
        help="Déjalo vacío para generar el resumen de todos los empleados activos de la empresa.",
    )

    @api.depends("reference_date")
    def _compute_week_range(self):
        for rec in self:
            ref = rec.reference_date or fields.Date.context_today(rec)
            monday = ref - timedelta(days=ref.weekday())
            rec.date_from = monday
            rec.date_to = monday + timedelta(days=6)

    def action_print_report(self):
        self.ensure_one()
        data = {
            "date_from": fields.Date.to_string(self.date_from),
            "date_to": fields.Date.to_string(self.date_to),
            "company_id": self.company_id.id,
            "department_id": self.department_id.id if self.department_id else False,
            "employee_ids": self.employee_ids.ids,
        }
        return self.env.ref(
            "hikvision_odoo_integration.action_report_weekly_employee_attendance"
        ).report_action([], data=data)


class ReportWeeklyEmployeeAttendance(models.AbstractModel):
    _name = "report.hikvision_odoo_integration.report_weekly_attendance_doc"
    _description = "Parser Reporte Semanal de Asistencias por Empleado"

    @staticmethod
    def _fmt_mins(total_mins):
        mins = max(0, int(round(total_mins or 0)))
        return "%02d:%02d" % (mins // 60, mins % 60)

    def _to_local(self, dt_utc, tz):
        if not dt_utc:
            return False
        return pytz.UTC.localize(dt_utc).astimezone(tz)

    @api.model
    def _get_report_values(self, docids, data=None):
        data = data or {}
        Attendance = self.env["hr.attendance"].sudo()
        Employee = self.env["hr.employee"].sudo()
        Leave = self.env["hr.leave"].sudo() if "hr.leave" in self.env else None

        company = (
            self.env["res.company"].sudo().browse(data["company_id"])
            if data.get("company_id")
            else self.env.company
        )
        default_tz_name = company.partner_id.tz or self.env.user.tz or "America/Mexico_City"
        sheets = []

        # Modo 1: Ejecutado desde el Asistente Semanal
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
                    self._build_employee_week_sheet(
                        emp, date_from, date_to, company, default_tz_name, Attendance, Leave
                    )
                )

        # Modo 2: Ejecutado desde registros seleccionados en Asistencias -> Gestión
        else:
            atts = Attendance.browse(docids).filtered(lambda a: a.employee_id and a.check_in)
            buckets = {}
            for att in atts:
                tz = pytz.timezone(att.employee_id.tz or default_tz_name)
                local_date = self._to_local(att.check_in, tz).date()
                monday = local_date - timedelta(days=local_date.weekday())
                buckets[(att.employee_id.id, monday)] = att.employee_id.name or ""

            for (emp_id, monday), _name in sorted(buckets.items(), key=lambda item: (item[0][1], item[1])):
                emp = Employee.browse(emp_id)
                emp_company = emp.company_id or company
                sheets.append(
                    self._build_employee_week_sheet(
                        emp, monday, monday + timedelta(days=6), emp_company, default_tz_name, Attendance, Leave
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

    def _build_employee_week_sheet(self, emp, date_from, date_to, company, default_tz_name, Attendance, Leave):
        tz = pytz.timezone(emp.tz or default_tz_name)
        start_utc = tz.localize(datetime.combine(date_from, time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
        end_utc = tz.localize(datetime.combine(date_to + timedelta(days=1), time.min)).astimezone(pytz.UTC).replace(tzinfo=None)

        week_atts = Attendance.search([
            ("employee_id", "=", emp.id),
            ("check_in", ">=", start_utc),
            ("check_in", "<", end_utc),
        ], order="check_in asc")

        atts_by_day = {}
        for att in week_atts:
            d = self._to_local(att.check_in, tz).date()
            atts_by_day.setdefault(d, []).append(att)

        leaves = Leave.search([
            ("employee_id", "=", emp.id),
            ("state", "=", "validate"),
            ("date_from", "<", end_utc),
            ("date_to", ">", start_utc),
        ]) if Leave is not None else []

        cal = emp.resource_calendar_id
        working_dows = set(cal.attendance_ids.mapped("dayofweek")) if cal else {"0", "1", "2", "3", "4", "5"}

        rows = []
        total_worked_mins = 0
        total_break_mins = 0
        days_worked = 0
        incident_count = 0

        for offset in range(7):
            cur_date = date_from + timedelta(days=offset)
            dow_str = str(cur_date.weekday())
            day_name = SPANISH_DAYS[cur_date.weekday()]
            day_atts = atts_by_day.get(cur_date, [])

            day_start_utc = tz.localize(datetime.combine(cur_date, time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
            day_end_utc = tz.localize(datetime.combine(cur_date + timedelta(days=1), time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
            day_leave = next(
                (lv for lv in leaves if lv.date_from < day_end_utc and lv.date_to > day_start_utc),
                None,
            )

            if not day_atts:
                if day_leave:
                    obs_text = f"Permiso aprobado: {day_leave.holiday_status_id.name}"
                    obs_type = "leave"
                elif dow_str not in working_dows:
                    obs_text = "Día de descanso"
                    obs_type = "rest"
                else:
                    obs_text = "Sin registro de asistencia"
                    obs_type = "absent"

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
                    "check_out": "-",
                    "is_open": False,
                    "break_str": "00:00",
                    "worked_str": "00:00",
                    "obs_text": obs_text,
                    "obs_type": obs_type,
                })
                continue

            days_worked += 1
            for att in day_atts:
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

                total_break_mins += break_mins
                total_worked_mins += work_mins

                raw_obs = (getattr(att, "observaciones", "") or "").strip()
                is_delay = bool(
                    getattr(att, "is_time_delay", False)
                    or getattr(att, "l10n_mx_edi_time_delay", False)
                )

                if raw_obs:
                    obs_text = raw_obs
                    obs_type = "incident"
                    incident_count += 1
                elif is_delay:
                    obs_text = "Retardo registrado"
                    obs_type = "incident"
                    incident_count += 1
                elif day_leave:
                    obs_text = f"Permiso: {day_leave.holiday_status_id.name}"
                    obs_type = "leave"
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
                    "break_str": self._fmt_mins(break_mins),
                    "worked_str": self._fmt_mins(work_mins),
                    "obs_text": obs_text,
                    "obs_type": obs_type,
                })

        emp_code = (
            getattr(emp, "hikvision_employee_id", False)
            or getattr(emp, "barcode", False)
            or getattr(emp, "pin", False)
            or str(emp.id)
        )

        return {
            "employee": emp,
            "company": company,
            "emp_code": emp_code,
            "department": emp.department_id.name or "Sin departamento",
            "job": emp.job_id.name or "Sin puesto",
            "schedule": cal.name if cal else "Estándar",
            "date_from_str": date_from.strftime("%d/%m/%Y"),
            "date_to_str": date_to.strftime("%d/%m/%Y"),
            "rows": rows,
            "days_worked": days_worked,
            "incident_count": incident_count,
            "total_break_str": self._fmt_mins(total_break_mins),
            "total_worked_str": self._fmt_mins(total_worked_mins),
            "total_worked_dec": round(total_worked_mins / 60.0, 2),
        }
