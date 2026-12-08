# -*- coding: utf-8 -*-
from datetime import datetime, time, timedelta
import pytz
from odoo import api, fields, models


def _fmt_hhmm(hours_float):
    if not hours_float or hours_float <= 0:
        return "00:00"
    total_mins = int(round(hours_float * 60.0))
    hrs, mins = divmod(total_mins, 60)
    return f"{hrs:02d}:{mins:02d}"


def _fmt_hhmm_or_dash(hours_float, is_active_day):
    if not is_active_day:
        return "--"
    return _fmt_hhmm(hours_float)


class HikvisionWeeklyAttendanceWizard(models.TransientModel):
    _name = "hikvision.weekly.attendance.wizard"
    _description = "Asistente de Resumen Semanal de Asistencia HERSAN"

    reference_date = fields.Date(
        string="Fecha de referencia",
        required=True,
        default=fields.Date.context_today,
    )
    date_from = fields.Date(
        string="Inicio de semana (Lunes)",
        compute="_compute_week_range",
        store=True,
    )
    date_to = fields.Date(
        string="Fin de semana (Domingo)",
        compute="_compute_week_range",
        store=True,
    )
    department_id = fields.Many2one(
        "hr.department",
        string="Departamento",
    )
    employee_ids = fields.Many2many(
        "hr.employee",
        string="Empleados",
    )

    @api.depends("reference_date")
    def _compute_week_range(self):
        for rec in self:
            if rec.reference_date:
                monday = rec.reference_date - timedelta(days=rec.reference_date.weekday())
                rec.date_from = monday
                rec.date_to = monday + timedelta(days=6)
            else:
                rec.date_from = False
                rec.date_to = False

    def action_print_weekly_report(self):
        self.ensure_one()
        data = {
            "date_from": fields.Date.to_string(self.date_from),
            "date_to": fields.Date.to_string(self.date_to),
            "department_id": self.department_id.id if self.department_id else False,
            "employee_ids": self.employee_ids.ids,
            "tz": self.env.context.get("tz") or self.env.user.tz or "America/Mexico_City",
        }
        return self.env.ref(
            "hikvision_odoo_integration.action_report_weekly_employee_attendance"
        ).report_action(None, data=data)


class ReportWeeklyEmployeeAttendance(models.AbstractModel):
    _name = "report.hikvision_odoo_integration.report_weekly_attendance_doc"
    _description = "Resumen Semanal de Asistencia por Empleado HERSAN HITECH"

    @api.model
    def _get_report_values(self, docids, data=None):
        data = data or {}
        tz_name = (
            data.get("tz")
            or self.env.context.get("tz")
            or self.env.user.tz
            or "America/Mexico_City"
        )
        tz = pytz.timezone(tz_name)
        now_local = datetime.now(pytz.UTC).astimezone(tz)

        week_start = None
        week_end = None
        employee_ids = data.get("employee_ids") or []
        department_id = data.get("department_id")

        if data.get("date_from") and data.get("date_to"):
            week_start = fields.Date.from_string(data["date_from"])
            week_end = fields.Date.from_string(data["date_to"])
        elif docids:
            records = self.env["hr.attendance"].browse(docids).exists()
            if records:
                first_dt = min(records.mapped("check_in"))
                local_d = pytz.UTC.localize(first_dt).astimezone(tz).date()
                week_start = local_d - timedelta(days=local_d.weekday())
                week_end = week_start + timedelta(days=6)
                if not employee_ids:
                    employee_ids = records.mapped("employee_id").ids

        if not week_start:
            today_d = now_local.date()
            week_start = today_d - timedelta(days=today_d.weekday())
            week_end = week_start + timedelta(days=6)

        emp_domain = [("active", "=", True)]
        if employee_ids:
            emp_domain.append(("id", "in", employee_ids))
        elif department_id:
            emp_domain.append(("department_id", "=", department_id))

        employees = self.env["hr.employee"].search(emp_domain, order="department_id, name")

        start_local = tz.localize(datetime.combine(week_start, time.min))
        end_local = tz.localize(datetime.combine(week_end, time.max))
        start_utc = start_local.astimezone(pytz.UTC).replace(tzinfo=None)
        end_utc = end_local.astimezone(pytz.UTC).replace(tzinfo=None)

        all_attendances = self.env["hr.attendance"].search(
            [
                ("employee_id", "in", employees.ids),
                ("check_in", ">=", start_utc),
                ("check_in", "<=", end_utc),
            ],
            order="check_in asc",
        )

        att_by_emp = {}
        for att in all_attendances:
            att_by_emp.setdefault(att.employee_id.id, []).append(att)

        day_names_short = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
        employee_sheets = []

        for emp in employees:
            sheet = self._build_employee_sheet(
                emp=emp,
                week_start=week_start,
                week_end=week_end,
                attendances=att_by_emp.get(emp.id, []),
                tz=tz,
                now_local=now_local,
                day_names_short=day_names_short,
            )
            employee_sheets.append(sheet)

        company = self.env.company
        return {
            "doc_ids": docids,
            "doc_model": "hr.attendance",
            "docs": all_attendances,
            "company": company,
            "week_start_str": week_start.strftime("%d/%m/%Y"),
            "week_end_str": week_end.strftime("%d/%m/%Y"),
            "issued_at_str": now_local.strftime("%d/%m/%Y %H:%M"),
            "employee_sheets": employee_sheets,
        }

    def _get_biometric_id(self, emp):
        for fname in ("hikvision_employee_id", "device_user_id", "pin", "barcode", "identification_id"):
            if fname in emp._fields and getattr(emp, fname):
                return str(getattr(emp, fname))
        return str(emp.id)

    def _get_schedule_map(self, emp):
        cal = emp.resource_calendar_id or emp.company_id.resource_calendar_id
        sched = {}
        if not cal:
            for d in range(5):
                sched[d] = {"start": 9.0, "end": 18.0, "expected_hours": 8.0}
            return sched

        for line in cal.attendance_ids:
            if getattr(line, "display_type", False):
                continue
            dow = int(line.dayofweek)
            dur = max(0.0, (line.hour_to or 0.0) - (line.hour_from or 0.0))
            if dow not in sched:
                sched[dow] = {
                    "start": line.hour_from or 0.0,
                    "end": line.hour_to or 0.0,
                    "expected_hours": dur,
                }
            else:
                sched[dow]["start"] = min(sched[dow]["start"], line.hour_from or 0.0)
                sched[dow]["end"] = max(sched[dow]["end"], line.hour_to or 0.0)
                sched[dow]["expected_hours"] += dur
        return sched

    def _to_local_str(self, dt_utc, tz, fmt="%H:%M:%S"):
        if not dt_utc:
            return "--"
        return pytz.UTC.localize(dt_utc).astimezone(tz).strftime(fmt)

    def _build_employee_sheet(self, emp, week_start, week_end, attendances, tz, now_local, day_names_short):
        sched_map = self._get_schedule_map(emp)
        att_by_date = {}
        for att in attendances:
            local_in = pytz.UTC.localize(att.check_in).astimezone(tz)
            att_by_date.setdefault(local_in.date(), []).append(att)

        workday_days = 0
        workday_hours = 0.0
        weekend_days = 0
        weekend_hours = 0.0

        ot_workday_hours = 0.0
        ot_weekend_hours = 0.0

        late_count = 0
        late_hours = 0.0
        early_count = 0
        early_hours = 0.0

        absent_days = 0
        absent_hours = 0.0
        leave_days = 0
        total_break_hours = 0.0

        rows = []
        today_local = now_local.date()

        for offset in range(7):
            cur_date = week_start + timedelta(days=offset)
            dow = cur_date.weekday()
            is_weekend = dow >= 5
            day_sched = sched_map.get(dow)
            is_scheduled_workday = bool(day_sched and day_sched.get("expected_hours", 0) > 0)
            day_atts = att_by_date.get(cur_date, [])

            in_1 = "--"
            out_1 = "--"
            in_2 = "--"
            out_2 = "--"
            in_3 = "--"
            out_3 = "--"

            worked_h = 0.0
            late_h = 0.0
            early_h = 0.0
            ot_wd_h = 0.0
            ot_we_h = 0.0
            abs_h = 0.0
            brk_h = 0.0
            status = "--"
            obs_list = []
            is_active_row = False

            if day_atts:
                is_active_row = True
                first_att = day_atts[0]
                last_att = day_atts[-1]

                in_1 = self._to_local_str(first_att.check_in, tz, "%H:%M:%S")
                if last_att.check_out:
                    out_1 = self._to_local_str(last_att.check_out, tz, "%H:%M:%S")
                else:
                    out_1 = "En turno"

                if "lunch_out" in first_att._fields and getattr(first_att, "lunch_out", False):
                    in_2 = self._to_local_str(first_att.lunch_out, tz, "%H:%M")
                if "lunch_in" in first_att._fields and getattr(first_att, "lunch_in", False):
                    out_2 = self._to_local_str(first_att.lunch_in, tz, "%H:%M")

                if "meal_out" in first_att._fields and getattr(first_att, "meal_out", False):
                    in_3 = self._to_local_str(first_att.meal_out, tz, "%H:%M")
                elif len(day_atts) > 1:
                    in_3 = self._to_local_str(day_atts[1].check_in, tz, "%H:%M")

                if "meal_in" in first_att._fields and getattr(first_att, "meal_in", False):
                    out_3 = self._to_local_str(first_att.meal_in, tz, "%H:%M")
                elif len(day_atts) > 1 and day_atts[1].check_out:
                    out_3 = self._to_local_str(day_atts[1].check_out, tz, "%H:%M")

                for att in day_atts:
                    if "worked_hours" in att._fields and att.worked_hours:
                        worked_h += float(att.worked_hours)
                    elif att.check_out:
                        worked_h += max(0.0, (att.check_out - att.check_in).total_seconds() / 3600.0)

                    if "break_duration" in att._fields and att.break_duration:
                        brk_h += float(att.break_duration)
                    else:
                        if "lunch_out" in att._fields and "lunch_in" in att._fields and att.lunch_out and att.lunch_in:
                            brk_h += max(0.0, (att.lunch_in - att.lunch_out).total_seconds() / 3600.0)
                        if "meal_out" in att._fields and "meal_in" in att._fields and att.meal_out and att.meal_in:
                            brk_h += max(0.0, (att.meal_in - att.meal_out).total_seconds() / 3600.0)

                    ot_val = 0.0
                    if "validated_overtime_hours" in att._fields and att.validated_overtime_hours:
                        ot_val = float(att.validated_overtime_hours)
                    elif "overtime_hours" in att._fields and att.overtime_hours:
                        ot_val = float(att.overtime_hours)
                    if is_weekend:
                        ot_we_h += ot_val
                    else:
                        ot_wd_h += ot_val

                    if "observations" in att._fields and att.observations:
                        obs_list.append(str(att.observations).strip())

                local_in_dt = pytz.UTC.localize(first_att.check_in).astimezone(tz)
                in_float = local_in_dt.hour + local_in_dt.minute / 60.0 + local_in_dt.second / 3600.0
                if "late_minutes" in first_att._fields and getattr(first_att, "late_minutes", 0) > 0:
                    late_h = float(first_att.late_minutes) / 60.0
                elif day_sched and in_float > (day_sched["start"] + 5.0 / 60.0):
                    late_h = max(0.0, in_float - day_sched["start"])
                    if not obs_list:
                        mins_late = int(round(late_h * 60.0))
                        obs_list.append(f"Llegó tarde ({local_in_dt.strftime('%H:%M')}, +{mins_late} min)")

                if last_att.check_out and day_sched:
                    local_out_dt = pytz.UTC.localize(last_att.check_out).astimezone(tz)
                    out_float = local_out_dt.hour + local_out_dt.minute / 60.0 + local_out_dt.second / 3600.0
                    if "early_leave_minutes" in last_att._fields and getattr(last_att, "early_leave_minutes", 0) > 0:
                        early_h = float(last_att.early_leave_minutes) / 60.0
                    elif out_float < (day_sched["end"] - 5.0 / 60.0):
                        early_h = max(0.0, day_sched["end"] - out_float)

                has_exc = any(
                    bool(getattr(a, "authorized_exception", False))
                    for a in day_atts
                    if "authorized_exception" in a._fields
                )

                if has_exc:
                    status = "Permiso autorizado"
                    leave_days += 1
                elif not last_att.check_out and cur_date == today_local:
                    status = "En turno (Retardo)" if late_h > 0 else "En turno"
                elif late_h > 0 and early_h > 0:
                    status = "Tarde y salida temprana"
                elif late_h > 0:
                    status = "Tarde"
                elif early_h > 0:
                    status = "Salida temprana"
                else:
                    status = "Normal"

                if is_weekend:
                    weekend_days += 1
                    weekend_hours += worked_h
                else:
                    workday_days += 1
                    workday_hours += worked_h

                ot_workday_hours += ot_wd_h
                ot_weekend_hours += ot_we_h
                total_break_hours += brk_h

                if late_h > 0:
                    late_count += 1
                    late_hours += late_h
                if early_h > 0:
                    early_count += 1
                    early_hours += early_h

            else:
                if not is_scheduled_workday or is_weekend:
                    status = "Descanso"
                    obs_list.append("Día de descanso")
                elif cur_date > today_local:
                    status = "--"
                    obs_list.append("Pendiente")
                else:
                    is_active_row = True
                    status = "Ausente"
                    abs_h = day_sched["expected_hours"] if day_sched else 8.0
                    absent_days += 1
                    absent_hours += abs_h
                    obs_list.append("Sin registro de asistencia")

            rows.append({
                "date_str": cur_date.strftime("%d/%m/%Y"),
                "day_name": day_names_short[dow],
                "in_1": in_1,
                "out_1": out_1,
                "in_2": in_2,
                "out_2": out_2,
                "in_3": in_3,
                "out_3": out_3,
                "worked_str": _fmt_hhmm_or_dash(worked_h, is_active_row),
                "late_str": _fmt_hhmm_or_dash(late_h, is_active_row),
                "early_str": _fmt_hhmm_or_dash(early_h, is_active_row),
                "ot_wd_str": _fmt_hhmm_or_dash(ot_wd_h, is_active_row),
                "ot_we_str": _fmt_hhmm_or_dash(ot_we_h, is_active_row),
                "abs_str": _fmt_hhmm_or_dash(abs_h, is_active_row),
                "brk_str": _fmt_hhmm_or_dash(brk_h, is_active_row),
                "status": status,
                "observations": "; ".join(dict.fromkeys(obs_list)) if obs_list else "",
            })

        total_worked_days = workday_days + weekend_days
        total_worked_hours = workday_hours + weekend_hours
        total_ot_hours = ot_workday_hours + ot_weekend_hours
        cal = emp.resource_calendar_id or emp.company_id.resource_calendar_id

        return {
            "employee_name": emp.name or "",
            "biometric_id": self._get_biometric_id(emp),
            "department_name": emp.department_id.name if emp.department_id else "Sin departamento",
            "schedule_name": cal.name if cal else "Horario Estándar",
            "rows": rows,
            "kpi": {
                "workday_days": workday_days,
                "workday_hours": _fmt_hhmm(workday_hours),
                "weekend_days": weekend_days,
                "weekend_hours": _fmt_hhmm(weekend_hours),
                "total_days": total_worked_days,
                "total_hours": _fmt_hhmm(total_worked_hours),
                "ot_workday_hours": _fmt_hhmm(ot_workday_hours),
                "ot_weekend_hours": _fmt_hhmm(ot_weekend_hours),
                "ot_total_hours": _fmt_hhmm(total_ot_hours),
                "late_count": late_count,
                "late_hours": _fmt_hhmm(late_hours),
                "early_count": early_count,
                "early_hours": _fmt_hhmm(early_hours),
                "absent_days": absent_days,
                "absent_hours": _fmt_hhmm(absent_hours),
                "leave_days": leave_days,
                "total_break_hours": _fmt_hhmm(total_break_hours),
            },
        }
