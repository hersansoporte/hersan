# -*- coding: utf-8 -*-
################################################################################
#
#    Cybrosys Technologies Pvt. Ltd. (Adapted for HERSAN HITECH Schedules)
#
#    Copyright (C) 2026-TODAY Cybrosys Technologies(<https://www.cybrosys.com>).
#    Author: Cybrosys Techno Solutions (odoo@cybrosys.com)
#
#    You can modify it under the terms of the GNU AFFERO
#    GENERAL PUBLIC LICENSE (AGPL v3), Version 3.
#
################################################################################
from datetime import datetime, time, timedelta
import pytz
from odoo.exceptions import UserError
from odoo import api, fields, models


class HikvisionLogs(models.Model):
    """Stores Hikvision attendance logs for auditing."""
    _name = 'hikvision.logs'
    _description = 'Hikvision Logs'

    date = fields.Date(
        string='Date',
        help="Date on which the attendance punch was recorded."
    )

    employee_id = fields.Many2one(
        'hr.employee',
        string='Employee',
        help="Employee associated with this Hikvision attendance log."
    )
    punch_type = fields.Selection([('0', 'Check In'), ('1', 'Check Out'),
                                   ('2', 'Break Out'), ('3', 'Break In'),
                                   ('4', 'Overtime In'), ('5', 'Overtime Out'),
                                   ('255', 'Duplicate')],
                                  string='Punching Type',
                                  help='Punching type of the attendance')
    attendance_type = fields.Selection([('1', 'Finger'), ('15', 'Face'),
                                        ('2', 'Type_2'), ('3', 'Password'),
                                        ('4', 'Card'), ('255', 'Duplicate')],
                                       string='Category',
                                       help="Attendance detecting methods")
    punching_time = fields.Datetime(string='Punching Time',
                                    help="Punching time in the device")


class HrAttendance(models.Model):
    _inherit = 'hr.attendance'

    EXIT_GRACE_MINUTES = 10

    almuerzo_out = fields.Datetime(string='Salida Almuerzo', readonly=True)
    almuerzo_in = fields.Datetime(string='Regreso Almuerzo', readonly=True)
    comida_out = fields.Datetime(string='Salida Comida', readonly=True)
    comida_in = fields.Datetime(string='Regreso Comida', readonly=True)
    missing_checkin_punch = fields.Datetime(
        string='Primer registro sin entrada',
        readonly=True,
        help="Hora real del primer toque cuando el colaborador omitió marcar Entrada.",
    )
    wrong_checkout_as_checkin = fields.Boolean(
        string='Marcó salida al entrar',
        readonly=True,
        default=False,
    )

    break_hours = fields.Float(
        string='Tiempo de descanso',
        compute='_compute_break_and_total_hours',
        store=True,
        readonly=True,
    )
    worked_hours = fields.Float(
        string='Tiempo trabajado',
        compute='_compute_worked_hours',
        store=True,
        readonly=True,
    )
    total_hours = fields.Float(
        string='Tiempo total',
        compute='_compute_break_and_total_hours',
        store=True,
        readonly=True,
    )
    weekly_worked_hours = fields.Float(
        string='Horas semana',
        compute='_compute_weekly_worked_hours',
        store=True,
        readonly=True,
    )
    observaciones = fields.Char(
        string='Observaciones',
        compute='_compute_observaciones',
        store=True,
        readonly=True,
    )
    excepcion_autorizada = fields.Boolean(
        string='Excepción autorizada',
        default=False,
        tracking=True,
        help='Marcar si el operador cuenta con permiso autorizado (cita médica, permiso personal, etc.).',
    )
    motivo_excepcion = fields.Selection(
        selection=[
            ('cita_medica', 'Cita médica'),
            ('permiso_personal', 'Permiso personal'),
            ('comision', 'Comisión de trabajo'),
            ('otro', 'Otro permiso autorizado'),
        ],
        string='Motivo de excepción',
        tracking=True,
    )
    nota_excepcion = fields.Char(
        string='Detalle de excepción',
        tracking=True,
    )

    def _hik_get_employee_calendar(self, employee):
        contract = getattr(employee, 'contract_id', False)
        return (contract and contract.resource_calendar_id) or employee.resource_calendar_id

    def _get_employee_local_tz(self, employee):
        calendar = self._hik_get_employee_calendar(employee)
        tz_name = (
            employee.tz
            or (calendar and calendar.tz)
            or self.env.user.tz
            or 'America/Mexico_City'
        )
        try:
            return pytz.timezone(tz_name)
        except pytz.UnknownTimeZoneError:
            return pytz.timezone('America/Mexico_City')


    def _float_hour_to_naive_utc(self, base_date, hour_float, local_tz):
        total_seconds = int(round(hour_float * 3600.0))
        days_offset, rem_seconds = divmod(total_seconds, 86400)
        hours, rem_seconds = divmod(rem_seconds, 3600)
        minutes, seconds = divmod(rem_seconds, 60)
        target_date = base_date + timedelta(days=days_offset)
        naive_local = datetime.combine(target_date, time(hours, minutes, seconds))
        localized = local_tz.localize(naive_local)
        return localized.astimezone(pytz.UTC).replace(tzinfo=None)

    def _get_calendar_day_lines(self, calendar, target_date):
        if not calendar:
            return self.env['resource.calendar.attendance']
        dow = str(target_date.weekday())
        lines = calendar.attendance_ids.filtered(lambda l: l.dayofweek == dow)
        if getattr(calendar, 'two_weeks_calendar', False):
            week_type = str(self.env['resource.calendar.attendance'].get_week_type(target_date))
            typed_lines = lines.filtered(lambda l: not l.week_type or l.week_type == week_type)
            if typed_lines:
                lines = typed_lines
        return lines

    def _get_scheduled_shift_info(self, employee, ref_dt_utc):
        """Return dict with scheduled start_utc, end_utc, almuerzo_mins, comida_mins for the shift."""
        info = {
            'start_utc': False,
            'end_utc': False,
            'almuerzo_mins': 15,
            'comida_mins': 45,
        }
        calendar = self._hik_get_employee_calendar(employee)
        if not calendar or not ref_dt_utc:
            return info

        local_tz = self._get_employee_local_tz(employee)
        local_dt = pytz.UTC.localize(ref_dt_utc).astimezone(local_tz)
        punch_hour = local_dt.hour + local_dt.minute / 60.0 + local_dt.second / 3600.0

        # Detectar si pertenece a turno nocturno (18:00 - 06:30)
        is_night = punch_hour >= 18.0 or punch_hour < 6.5
        if is_night:
            shift_date = local_dt.date() if punch_hour >= 18.0 else (local_dt.date() - timedelta(days=1))
            next_date = shift_date + timedelta(days=1)
            evening_lines = self._get_calendar_day_lines(calendar, shift_date)
            morning_lines = self._get_calendar_day_lines(calendar, next_date)

            evening_work = evening_lines.filtered(lambda l: l.day_period != 'lunch' and l.hour_from >= 17.0)
            morning_work = morning_lines.filtered(lambda l: l.day_period != 'lunch' and l.hour_to <= 12.0)

            if evening_work:
                start_hour = min(evening_work.mapped('hour_from'))
                info['start_utc'] = self._float_hour_to_naive_utc(shift_date, start_hour, local_tz)
            if morning_work:
                end_hour = max(morning_work.mapped('hour_to'))
                info['end_utc'] = self._float_hour_to_naive_utc(next_date, end_hour, local_tz)

            night_lunch = (
                evening_lines.filtered(lambda l: l.day_period == 'lunch' and l.hour_from >= 18.0)
                | morning_lines.filtered(lambda l: l.day_period == 'lunch' and l.hour_to <= 12.0)
            )
            if night_lunch:
                info['comida_mins'] = int(round(sum((l.hour_to - l.hour_from) * 60.0 for l in night_lunch)))
            return info

        # Turno diurno / mixto
        shift_date = local_dt.date()
        day_lines = self._get_calendar_day_lines(calendar, shift_date)
        work_lines = day_lines.filtered(lambda l: l.day_period != 'lunch')
        lunch_lines = day_lines.filtered(lambda l: l.day_period == 'lunch')

        if work_lines:
            start_hour = min(work_lines.mapped('hour_from'))
            end_hour = max(work_lines.mapped('hour_to'))
            info['start_utc'] = self._float_hour_to_naive_utc(shift_date, start_hour, local_tz)
            info['end_utc'] = self._float_hour_to_naive_utc(shift_date, end_hour, local_tz)

        if lunch_lines:
            almuerzo_slots = lunch_lines.filtered(
                lambda l: 'almuerzo' in (l.name or '').lower() or l.hour_from < 12.5
            )
            comida_slots = lunch_lines - almuerzo_slots
            if almuerzo_slots:
                info['almuerzo_mins'] = int(round(sum((l.hour_to - l.hour_from) * 60.0 for l in almuerzo_slots)))
            if comida_slots:
                info['comida_mins'] = int(round(sum((l.hour_to - l.hour_from) * 60.0 for l in comida_slots)))

        return info

    def _is_shift_arrival_window(self, employee, punch_dt):
        """Return True if a checkOut punch without an open shift was actually an arrival punch."""
        sched = self._get_scheduled_shift_info(employee, punch_dt)
        if sched['start_utc']:
            diff_mins = (punch_dt - sched['start_utc']).total_seconds() / 60.0
            return -120.0 <= diff_mins <= 90.0

        local_tz = self._get_employee_local_tz(employee)
        local_dt = pytz.UTC.localize(punch_dt).astimezone(local_tz)
        punch_hour = local_dt.hour + local_dt.minute / 60.0
        return (5.0 <= punch_hour <= 10.5) or (17.5 <= punch_hour <= 20.5)

    def _resolve_unlabeled_status(self, employee, open_att, punch_dt, raw_status):
        """Normalize overtimeIn/overtimeOut/duplicate punches into standard attendance events."""
        status = (raw_status or '').strip()
        if status in ('checkIn', 'breakOut', 'breakIn', 'checkOut'):
            return status

        if status in ('overtimeOut', '5'):
            return 'checkOut'

        # Para overtimeIn ('4') o Duplicate ('255' / sin boton en pantalla)
        if not open_att:
            return 'checkIn'

        sched = self._get_scheduled_shift_info(employee, open_att.check_in)
        elapsed_hours = (punch_dt - open_att.check_in).total_seconds() / 3600.0

        if sched['end_utc'] and punch_dt >= (sched['end_utc'] - timedelta(minutes=45)):
            return 'checkOut'
        if not sched['end_utc'] and elapsed_hours >= 7.5:
            return 'checkOut'

        if (open_att.almuerzo_out and not open_att.almuerzo_in) or (
            open_att.comida_out and not open_att.comida_in
        ):
            return 'breakIn'

        return 'breakOut'

    def _get_attendance_duration_seconds(self):
        """Return (break_seconds, worked_seconds, total_seconds) using actual punches."""
        self.ensure_one()
        break_seconds = 0.0
        if (
            self.almuerzo_out
            and self.almuerzo_in
            and self.almuerzo_in > self.almuerzo_out
        ):
            break_seconds += (self.almuerzo_in - self.almuerzo_out).total_seconds()
        if (
            self.comida_out
            and self.comida_in
            and self.comida_in > self.comida_out
        ):
            break_seconds += (self.comida_in - self.comida_out).total_seconds()

        if self.check_in and self.check_out and self.check_out >= self.check_in:
            total_seconds = (self.check_out - self.check_in).total_seconds()
            worked_seconds = max(0.0, total_seconds - break_seconds)
        else:
            total_seconds = 0.0
            worked_seconds = 0.0

        return break_seconds, worked_seconds, total_seconds

    @api.depends('check_in', 'check_out', 'almuerzo_out', 'almuerzo_in', 'comida_out', 'comida_in')
    def _compute_worked_hours(self):
        super()._compute_worked_hours()
        for attendance in self:
            if attendance.check_in and attendance.check_out:
                _, worked_seconds, _ = attendance._get_attendance_duration_seconds()
                worked_val = worked_seconds / 3600.0
                attendance.worked_hours = worked_val
                if 'hik_worked_hours' in attendance._fields:
                    attendance.hik_worked_hours = worked_val

    @api.depends('check_in', 'check_out', 'almuerzo_out', 'almuerzo_in', 'comida_out', 'comida_in')
    def _compute_break_and_total_hours(self):
        for attendance in self:
            break_seconds, _, total_seconds = attendance._get_attendance_duration_seconds()
            attendance.break_hours = max(0.0, break_seconds / 3600.0)
            attendance.total_hours = max(0.0, total_seconds / 3600.0)

    def _get_week_bounds_utc(self, employee, ref_dt_utc):
        local_tz = self._get_employee_local_tz(employee)
        local_dt = pytz.UTC.localize(ref_dt_utc).astimezone(local_tz)
        week_start_local = (local_dt - timedelta(days=local_dt.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        week_end_local = week_start_local + timedelta(days=7)
        return (
            week_start_local.astimezone(pytz.UTC).replace(tzinfo=None),
            week_end_local.astimezone(pytz.UTC).replace(tzinfo=None),
        )

    @api.depends('employee_id', 'check_in', 'check_out', 'worked_hours', 'almuerzo_out', 'almuerzo_in', 'comida_out', 'comida_in')
    def _compute_weekly_worked_hours(self):
        for attendance in self:
            if not attendance.employee_id or not attendance.check_in:
                attendance.weekly_worked_hours = 0.0
                continue
            week_start_utc, week_end_utc = attendance._get_week_bounds_utc(
                attendance.employee_id, attendance.check_in
            )
            week_recs = self.search([
                ('employee_id', '=', attendance.employee_id.id),
                ('check_in', '>=', week_start_utc),
                ('check_in', '<', week_end_utc),
            ])
            total_week = sum(week_recs.mapped('worked_hours'))
            attendance.weekly_worked_hours = max(0.0, total_week)

    def _get_approved_leaves_for_day(self, local_tz, local_in):
        if 'hr.leave' not in self.env or not self.employee_id:
            return []
        day_start_local = local_in.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end_local = day_start_local + timedelta(days=1)
        day_start_utc = day_start_local.astimezone(pytz.UTC).replace(tzinfo=None)
        day_end_utc = day_end_local.astimezone(pytz.UTC).replace(tzinfo=None)
        return self.env['hr.leave'].sudo().search([
            ('employee_id', '=', self.employee_id.id),
            ('state', '=', 'validate'),
            ('date_from', '<', day_end_utc),
            ('date_to', '>', day_start_utc),
        ], order='date_from asc')

    @api.depends(
        'employee_id',
        'check_in',
        'check_out',
        'almuerzo_out',
        'almuerzo_in',
        'comida_out',
        'comida_in',
        'missing_checkin_punch',
        'wrong_checkout_as_checkin',
        'excepcion_autorizada',
        'motivo_excepcion',
        'nota_excepcion',
    )
    def _compute_observaciones(self):
        motivo_labels = dict(self._fields['motivo_excepcion'].selection)
        for attendance in self:
            if not attendance.employee_id or not attendance.check_in:
                attendance.observaciones = False
                continue

            notes = []
            local_tz = attendance._get_employee_local_tz(attendance.employee_id)
            sched = attendance._get_scheduled_shift_info(attendance.employee_id, attendance.check_in)
            local_in = pytz.UTC.localize(attendance.check_in).astimezone(local_tz)
            approved_leaves = attendance._get_approved_leaves_for_day(local_tz, local_in)

            morning_leave = False
            afternoon_leave = False
            for lv in approved_leaves:
                lv_start = pytz.UTC.localize(lv.date_from).astimezone(local_tz)
                lv_end = pytz.UTC.localize(lv.date_to).astimezone(local_tz)
                if sched['start_utc']:
                    sched_in = pytz.UTC.localize(sched['start_utc']).astimezone(local_tz)
                    if lv_start <= sched_in + timedelta(minutes=15) and local_in <= lv_end + timedelta(minutes=15):
                        morning_leave = lv
                if sched['end_utc']:
                    sched_out = pytz.UTC.localize(sched['end_utc']).astimezone(local_tz)
                    if lv_end >= sched_out - timedelta(minutes=15):
                        afternoon_leave = lv

            if attendance.wrong_checkout_as_checkin:
                notes.append("Marcó Salida en checador al entrar (ajustado a Entrada)")

            if attendance.missing_checkin_punch:
                local_first = pytz.UTC.localize(attendance.missing_checkin_punch).astimezone(local_tz)
                late_suffix = ""
                if sched['start_utc'] and not attendance.excepcion_autorizada and not morning_leave:
                    local_sched_in = pytz.UTC.localize(sched['start_utc']).astimezone(local_tz)
                    if local_first.replace(second=0, microsecond=0) > local_sched_in.replace(second=0, microsecond=0):
                        late_suffix = " - Llegó tarde"
                notes.append(
                    f"Sin checada de entrada (llegada detectada {local_first.strftime('%H:%M')}, "
                    f"entrada asignada {local_in.strftime('%H:%M')}){late_suffix}"
                )
            elif sched['start_utc']:
                local_sched_in = pytz.UTC.localize(sched['start_utc']).astimezone(local_tz)
                in_cmp = local_in.replace(second=0, microsecond=0)
                sched_in_cmp = local_sched_in.replace(second=0, microsecond=0)
                if in_cmp > sched_in_cmp:
                    if morning_leave:
                        lv_s = pytz.UTC.localize(morning_leave.date_from).astimezone(local_tz).strftime('%H:%M')
                        lv_e = pytz.UTC.localize(morning_leave.date_to).astimezone(local_tz).strftime('%H:%M')
                        notes.append(f"Entrada autorizada: {morning_leave.holiday_status_id.name} ({lv_s} - {lv_e})")
                    elif not attendance.excepcion_autorizada:
                        late_mins = int((in_cmp - sched_in_cmp).total_seconds() // 60)
                        notes.append(f"Llegó tarde ({local_in.strftime('%H:%M')}, +{late_mins} min)")

            if (
                attendance.almuerzo_out
                and attendance.almuerzo_in
                and attendance.almuerzo_in > attendance.almuerzo_out
            ):
                alm_mins = int((attendance.almuerzo_in - attendance.almuerzo_out).total_seconds() // 60)
                allowed_alm = sched['almuerzo_mins']
                if alm_mins > allowed_alm:
                    notes.append(f"Regresó tarde del almuerzo ({alm_mins} min / {allowed_alm} min)")

            if (
                attendance.comida_out
                and attendance.comida_in
                and attendance.comida_in > attendance.comida_out
            ):
                com_mins = int((attendance.comida_in - attendance.comida_out).total_seconds() // 60)
                allowed_com = sched['comida_mins']
                if com_mins > allowed_com:
                    notes.append(f"Regresó tarde de la comida ({com_mins} min / {allowed_com} min)")

            if attendance.check_out and sched['end_utc']:
                local_out = pytz.UTC.localize(attendance.check_out).astimezone(local_tz)
                local_sched_out = pytz.UTC.localize(sched['end_utc']).astimezone(local_tz)
                out_cmp = local_out.replace(second=0, microsecond=0)
                sched_out_cmp = local_sched_out.replace(second=0, microsecond=0)
                diff_out_mins = int((out_cmp - sched_out_cmp).total_seconds() // 60)
                if diff_out_mins < -5:
                    if afternoon_leave:
                        lv_s = pytz.UTC.localize(afternoon_leave.date_from).astimezone(local_tz).strftime('%H:%M')
                        lv_e = pytz.UTC.localize(afternoon_leave.date_to).astimezone(local_tz).strftime('%H:%M')
                        notes.append(f"Salida autorizada: {afternoon_leave.holiday_status_id.name} ({lv_s} - {lv_e})")
                    elif not attendance.excepcion_autorizada:
                        notes.append(f"Salió temprano ({local_out.strftime('%H:%M')}, {abs(diff_out_mins)} min antes)")
                elif diff_out_mins > attendance.EXIT_GRACE_MINUTES:
                    notes.append(f"Se fue tarde ({local_out.strftime('%H:%M')}, +{diff_out_mins} min)")
            elif afternoon_leave:
                lv_s = pytz.UTC.localize(afternoon_leave.date_from).astimezone(local_tz).strftime('%H:%M')
                lv_e = pytz.UTC.localize(afternoon_leave.date_to).astimezone(local_tz).strftime('%H:%M')
                notes.append(f"Permiso aprobado: {afternoon_leave.holiday_status_id.name} ({lv_s} - {lv_e})")

            if attendance.excepcion_autorizada:
                motivo_txt = motivo_labels.get(attendance.motivo_excepcion, 'Permiso autorizado')
                if attendance.nota_excepcion:
                    notes.append(f"Excepción autorizada: {motivo_txt} ({attendance.nota_excepcion})")
                else:
                    notes.append(f"Excepción autorizada: {motivo_txt}")

            attendance.observaciones = " | ".join(notes) if notes else False

    def _recompute_sibling_week_records(self):
        """Keep weekly_worked_hours synchronized across all days of the same employee week."""
        if self.env.context.get('skip_weekly_sync'):
            return
        affected_weeks = set()
        for rec in self:
            if rec.employee_id and rec.check_in:
                w_start, w_end = rec._get_week_bounds_utc(rec.employee_id, rec.check_in)
                affected_weeks.add((rec.employee_id.id, w_start, w_end))

        for emp_id, w_start, w_end in affected_weeks:
            week_recs = self.search([
                ('employee_id', '=', emp_id),
                ('check_in', '>=', w_start),
                ('check_in', '<', w_end),
            ])
            if week_recs:
                total_week = max(0.0, sum(week_recs.mapped('worked_hours')))
                locked_ids = set()
                if 'hr.work.entry' in self.env and 'attendance_id' in self.env['hr.work.entry']._fields:
                    locked_ids = set(
                        self.env['hr.work.entry'].sudo().search([
                            ('attendance_id', 'in', week_recs.ids),
                            ('state', '=', 'validated'),
                        ]).mapped('attendance_id').ids
                    )
                writable_recs = week_recs.filtered(lambda r: r.id not in locked_ids)
                if writable_recs:
                    writable_recs.with_context(skip_weekly_sync=True).write({
                        'weekly_worked_hours': total_week,
                    })
                locked_recs = week_recs.filtered(lambda r: r.id in locked_ids)
                if locked_recs:
                    self.env.cr.execute(
                        "UPDATE hr_attendance SET weekly_worked_hours = %s WHERE id IN %s",
                        (total_week, tuple(locked_recs.ids)),
                    )
                    locked_recs.invalidate_recordset(['weekly_worked_hours'])

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._recompute_sibling_week_records()
        return records

    def write(self, vals):
        res = super().write(vals)
        trigger_fields = {
            'employee_id', 'check_in', 'check_out',
            'almuerzo_out', 'almuerzo_in', 'comida_out', 'comida_in', 'worked_hours',
        }
        if trigger_fields.intersection(vals.keys()):
            self._recompute_sibling_week_records()
        return res

    def _classify_break_slot(self, employee, punch_dt_utc):
        local_tz = self._get_employee_local_tz(employee)
        local_dt = pytz.UTC.localize(punch_dt_utc).astimezone(local_tz)
        dow = str(local_dt.weekday())
        punch_hour = local_dt.hour + local_dt.minute / 60.0 + local_dt.second / 3600.0

        # Turno nocturno (19:00 - 06:30): solo tiene Cena
        if punch_hour >= 19.0 or punch_hour < 6.5:
            return 'comida'

        calendar = self._hik_get_employee_calendar(employee)
        lunch_lines = (
            calendar.attendance_ids.filtered(lambda l: l.day_period == 'lunch')
            if calendar
            else self.env['resource.calendar.attendance']
        )
        day_lunch = lunch_lines.filtered(lambda l: l.dayofweek == dow) or lunch_lines
        daytime_breaks = day_lunch.filtered(lambda l: 6.5 <= l.hour_from < 19.0)

        if daytime_breaks:
            almuerzo_slots = daytime_breaks.filtered(
                lambda l: 'almuerzo' in (l.name or '').lower() or l.hour_from < 12.5
            )
            comida_slots = daytime_breaks - almuerzo_slots

            # Horarios con Almuerzo (10:00 - 10:15) y Comida (14:45 - 15:30)
            if almuerzo_slots and comida_slots:
                alm_mid = sum((l.hour_from + l.hour_to) / 2.0 for l in almuerzo_slots) / len(almuerzo_slots)
                com_mid = sum((l.hour_from + l.hour_to) / 2.0 for l in comida_slots) / len(comida_slots)
                cutoff = (alm_mid + com_mid) / 2.0
                return 'almuerzo' if punch_hour < cutoff else 'comida'

            # Horarios sin Almuerzo (ej. Standard 48 hours/week 14:00 - 14:30)
            if not almuerzo_slots and comida_slots:
                return 'almuerzo' if punch_hour < 11.5 else 'comida'

        # Sin contrato ni calendario asignado: antes de 12:30 es Almuerzo, desde 12:30 es Comida
        return 'almuerzo' if punch_hour < 12.5 else 'comida'

    def _build_missing_checkin_vals(self, employee, punch_dt):
        """Fill check_in with scheduled shift start without overlapping prior attendances."""
        sched = self._get_scheduled_shift_info(employee, punch_dt)
        sched_start = sched['start_utc']
        checkin_val = sched_start if (sched_start and sched_start <= punch_dt) else punch_dt

        prev_att = self.sudo().search([
            ('employee_id', '=', employee.id),
            ('check_in', '<=', punch_dt),
        ], order='check_out desc, check_in desc', limit=1)
        if prev_att and prev_att.check_out and prev_att.check_out >= checkin_val:
            checkin_val = min(punch_dt, prev_att.check_out + timedelta(seconds=1))

        return {
            'employee_id': employee.id,
            'check_in': checkin_val,
            'missing_checkin_punch': punch_dt if sched_start else False,
        }

    def _is_attendance_locked_by_work_entry(self, att):
        if not att:
            return False
        if 'hr.work.entry' in self.env and 'attendance_id' in self.env['hr.work.entry']._fields:
            return bool(self.env['hr.work.entry'].sudo().search_count([
                ('attendance_id', 'in', att.ids),
                ('state', '=', 'validated'),
            ]))
        return False

    def _safe_attendance_write(self, att, vals, is_stale_close=False):
        if not att or not vals:
            return False
        if self._is_attendance_locked_by_work_entry(att):
            if is_stale_close and 'check_out' in vals:
                self.env.cr.execute(
                    "UPDATE hr_attendance SET check_out = %s WHERE id IN %s",
                    (vals['check_out'], tuple(att.ids)),
                )
                att.invalidate_recordset(['check_out'])
            return False
        try:
            with self.env.cr.savepoint():
                return att.write(vals)
        except UserError:
            if is_stale_close and 'check_out' in vals:
                self.env.cr.execute(
                    "UPDATE hr_attendance SET check_out = %s WHERE id IN %s",
                    (vals['check_out'], tuple(att.ids)),
                )
                att.invalidate_recordset(['check_out'])
            return False

    @api.model
    def _process_hikvision_punch(self, employee, punch_dt, status):
        open_att = self.search([
            ('employee_id', '=', employee.id),
            ('check_out', '=', False),
        ], order='check_in desc', limit=1)

        if open_att and (punch_dt - open_att.check_in).total_seconds() > 16 * 3600:
            fallback_out = (
                open_att.comida_in
                or open_att.comida_out
                or open_att.almuerzo_in
                or open_att.almuerzo_out
                or open_att.check_in
            )
            self._safe_attendance_write(open_att, {'check_out': fallback_out}, is_stale_close=True)
            open_att = self.env['hr.attendance']

        status = self._resolve_unlabeled_status(employee, open_att, punch_dt, status)

        if not open_att:
            covering_closed = self.sudo().search([
                ('employee_id', '=', employee.id),
                ('check_out', '!=', False),
                ('check_in', '<=', punch_dt + timedelta(minutes=5)),
                ('check_out', '>=', punch_dt - timedelta(hours=2)),
            ], order='check_out desc', limit=1)
            if covering_closed:
                return covering_closed

        if status == 'checkIn':
            if not open_att:
                return self.create({
                    'employee_id': employee.id,
                    'check_in': punch_dt,
                })
            if open_att.almuerzo_out and not open_att.almuerzo_in and not (open_att.comida_out and not open_att.comida_in):
                self._safe_attendance_write(open_att, {'almuerzo_in': punch_dt})
            elif open_att.comida_out and not open_att.comida_in:
                self._safe_attendance_write(open_att, {'comida_in': punch_dt})
            return open_att

        if status == 'breakOut':
            if not open_att:
                open_att = self.create(self._build_missing_checkin_vals(employee, punch_dt))
            slot = self._classify_break_slot(employee, punch_dt)
            if slot == 'almuerzo':
                if not open_att.almuerzo_out:
                    self._safe_attendance_write(open_att, {'almuerzo_out': punch_dt})
                elif not open_att.comida_out and punch_dt > (open_att.almuerzo_in or open_att.almuerzo_out):
                    self._safe_attendance_write(open_att, {'comida_out': punch_dt})
            else:
                if not open_att.comida_out:
                    self._safe_attendance_write(open_att, {'comida_out': punch_dt})
                elif not open_att.almuerzo_out and punch_dt > (open_att.comida_in or open_att.comida_out):
                    self._safe_attendance_write(open_att, {
                        'almuerzo_out': open_att.comida_out,
                        'almuerzo_in': open_att.comida_in,
                        'comida_out': punch_dt,
                        'comida_in': False,
                    })
            return open_att

        if status == 'breakIn':
            if not open_att:
                return self.create(self._build_missing_checkin_vals(employee, punch_dt))
            if open_att.almuerzo_out and not open_att.almuerzo_in and not (open_att.comida_out and not open_att.comida_in):
                self._safe_attendance_write(open_att, {'almuerzo_in': punch_dt})
            elif open_att.comida_out and not open_att.comida_in:
                self._safe_attendance_write(open_att, {'comida_in': punch_dt})
            else:
                slot = self._classify_break_slot(employee, punch_dt)
                if slot == 'almuerzo' and not open_att.almuerzo_in:
                    self._safe_attendance_write(open_att, {'almuerzo_in': punch_dt})
                elif not open_att.comida_in:
                    self._safe_attendance_write(open_att, {'comida_in': punch_dt})
            return open_att

        if status == 'checkOut':
            if open_att:
                if open_att.wrong_checkout_as_checkin and (punch_dt - open_att.check_in).total_seconds() < 2700:
                    return open_att
                if punch_dt >= open_att.check_in:
                    self._safe_attendance_write(open_att, {'check_out': punch_dt})
                return open_att
            if self._is_shift_arrival_window(employee, punch_dt):
                return self.create({
                    'employee_id': employee.id,
                    'check_in': punch_dt,
                    'wrong_checkout_as_checkin': True,
                })
            vals = self._build_missing_checkin_vals(employee, punch_dt)
            vals['check_out'] = punch_dt
            return self.create(vals)


class HrLeave(models.Model):
    _inherit = 'hr.leave'

    def write(self, vals):
        res = super().write(vals)
        if vals.get('state') == 'validate' and 'hr.attendance' in self.env:
            Attendance = self.env['hr.attendance'].sudo()
            for leave in self:
                if leave.employee_id and leave.date_from and leave.date_to:
                    atts = Attendance.search([
                        ('employee_id', '=', leave.employee_id.id),
                        ('check_in', '>=', leave.date_from - timedelta(days=1)),
                        ('check_in', '<=', leave.date_to + timedelta(days=1)),
                    ])
                    if atts:
                        atts._compute_observaciones()
        return res
        
class ResourceCalendarAttendance(models.Model):
    _inherit = 'resource.calendar.attendance'

    @api.model
    def get_week_type(self, date):
        res = super().get_week_type(date)
        return str(1 - int(res))

