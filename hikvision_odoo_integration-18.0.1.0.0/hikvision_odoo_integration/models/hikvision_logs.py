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
import logging

import pytz

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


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
    punch_type = fields.Selection(
        [
            ('0', 'Check In'),
            ('1', 'Check Out'),
            ('2', 'Break Out'),
            ('3', 'Break In'),
            ('4', 'Overtime In'),
            ('5', 'Overtime Out'),
            ('6', 'Mobile Punch'),
            ('255', 'Duplicate'),
        ],
        string='Punching Type',
        help='Punching type of the attendance',
    )
    attendance_type = fields.Selection(
        [
            ('1', 'Finger'),
            ('15', 'Face'),
            ('16', 'Mobile / App'),
            ('2', 'Type_2'),
            ('3', 'Password'),
            ('4', 'Card'),
            ('255', 'Duplicate'),
        ],
        string='Category',
        help="Attendance detecting methods",
    )
    punching_time = fields.Datetime(
        string='Punching Time',
        help="Punching time in the device",
    )


class HrAttendance(models.Model):
    _inherit = 'hr.attendance'

    LATE_GRACE_MINUTES = 5
    EXIT_GRACE_MINUTES = 10
    MAX_OPEN_SHIFT_HOURS = 16.0

    almuerzo_out = fields.Datetime(string='Salida Almuerzo', readonly=True)
    almuerzo_in = fields.Datetime(string='Regreso Almuerzo', readonly=True)
    comida_out = fields.Datetime(string='Salida Comida', readonly=True)
    comida_in = fields.Datetime(string='Regreso Comida', readonly=True)
    auto_closed_checkout = fields.Boolean(
        string='Cierre automático de salida',
        readonly=True,
        default=False,
    )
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

    mobile_checkin = fields.Boolean(
        string='Entrada móvil',
        readonly=True,
        default=False,
    )
    mobile_almuerzo_out = fields.Boolean(
        string='Salida almuerzo móvil',
        readonly=True,
        default=False,
    )
    mobile_almuerzo_in = fields.Boolean(
        string='Regreso almuerzo móvil',
        readonly=True,
        default=False,
    )
    mobile_comida_out = fields.Boolean(
        string='Salida comida móvil',
        readonly=True,
        default=False,
    )
    mobile_comida_in = fields.Boolean(
        string='Regreso comida móvil',
        readonly=True,
        default=False,
    )
    mobile_checkout = fields.Boolean(
        string='Salida móvil',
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

    def _hik_get_week_type(self, calendar, target_date):
        """Return '0' or '1' for 2-week rotating calendars without altering global Odoo parity.

        Controlled by ir.config_parameter 'hikvision_odoo_integration.invert_two_weeks_parity'
        (defaults to 'False' to match HERSAN production Turno 1/2 rotation).
        """
        if not calendar or not getattr(calendar, 'two_weeks_calendar', False):
            return False
        raw_week = int(self.env['resource.calendar.attendance'].get_week_type(target_date))
        invert = str(
            self.env['ir.config_parameter'].sudo().get_param(
                'hikvision_odoo_integration.invert_two_weeks_parity', 'False'
            )
        ).lower() in ('true', '1', 'yes')
        return str(1 - raw_week if invert else raw_week)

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
        lines = calendar.attendance_ids.filtered(
            lambda l: (
                not l.display_type
                and l.hour_to > l.hour_from
                and l.dayofweek == dow
            )
        )
        if getattr(calendar, 'two_weeks_calendar', False):
            week_type = self._hik_get_week_type(calendar, target_date)
            lines = lines.filtered(lambda l: not l.week_type or l.week_type == week_type)
        return lines

    def _calendar_has_overnight_shift(self, calendar):
        """Return True if the calendar defines any shift crossing midnight."""
        if not calendar:
            return False
        return bool(calendar.attendance_ids.filtered(
            lambda l: (
                not l.display_type
                and l.hour_to > l.hour_from
                and (l.hour_to >= 23.0 or l.hour_from < 4.0)
            )
        ))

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
        today = local_dt.date()

        night_shift_date = today if punch_hour >= 12.0 else (today - timedelta(days=1))
        night_next_date = night_shift_date + timedelta(days=1)
        evening_lines = self._get_calendar_day_lines(calendar, night_shift_date)
        morning_lines = self._get_calendar_day_lines(calendar, night_next_date)
        evening_work = evening_lines.filtered(
            lambda l: l.day_period != 'lunch' and l.hour_from >= 17.0 and l.hour_to >= 23.0
        )
        morning_work = morning_lines.filtered(
            lambda l: l.day_period != 'lunch' and l.hour_from < 4.0 and l.hour_to <= 12.0
        )

        use_night = False
        if evening_work and morning_work:
            night_start = min(evening_work.mapped('hour_from'))
            night_end = max(morning_work.mapped('hour_to'))
            if punch_hour >= 12.0 and punch_hour >= (night_start - 2.5):
                use_night = True
            elif punch_hour < 12.0 and punch_hour <= (night_end + 2.5):
                use_night = True

        if use_night:
            start_hour = min(evening_work.mapped('hour_from'))
            end_hour = max(morning_work.mapped('hour_to'))
            info['start_utc'] = self._float_hour_to_naive_utc(night_shift_date, start_hour, local_tz)
            info['end_utc'] = self._float_hour_to_naive_utc(night_next_date, end_hour, local_tz)

            night_lunch = (
                evening_lines.filtered(lambda l: l.day_period == 'lunch' and l.hour_from >= 18.0)
                | morning_lines.filtered(
                    lambda l: l.day_period == 'lunch' and l.hour_from < 4.0 and l.hour_to <= 12.0
                )
            )
            if night_lunch:
                info['comida_mins'] = int(round(sum((l.hour_to - l.hour_from) * 60.0 for l in night_lunch)))
            return info

        day_lines = self._get_calendar_day_lines(calendar, today)
        prev_lines = self._get_calendar_day_lines(calendar, today - timedelta(days=1))
        has_prev_evening = bool(prev_lines.filtered(
            lambda l: l.day_period != 'lunch' and l.hour_from >= 17.0 and l.hour_to >= 23.0
        ))
        work_lines = day_lines.filtered(
            lambda l: (
                l.day_period != 'lunch'
                and not (l.hour_from >= 17.0 and l.hour_to >= 23.0)
                and not (has_prev_evening and l.hour_from < 4.0)
            )
        )
        lunch_lines = day_lines.filtered(
            lambda l: (
                l.day_period == 'lunch'
                and not (l.hour_from >= 18.0 and l.hour_to >= 23.0)
                and not (has_prev_evening and l.hour_from < 4.0)
            )
        )

        if work_lines:
            start_hour = min(work_lines.mapped('hour_from'))
            end_hour = max(work_lines.mapped('hour_to'))
            info['start_utc'] = self._float_hour_to_naive_utc(today, start_hour, local_tz)
            info['end_utc'] = self._float_hour_to_naive_utc(today, end_hour, local_tz)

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
        if 5.0 <= punch_hour <= 10.5:
            return True
        calendar = self._hik_get_employee_calendar(employee)
        return self._calendar_has_overnight_shift(calendar) and (17.5 <= punch_hour <= 20.5)

    def _resolve_unlabeled_status(self, employee, open_att, punch_dt, raw_status):
        """Normalize overtimeIn/overtimeOut/duplicate/mobilePunch into standard attendance events."""
        code_map = {
            '0': 'checkIn',
            '1': 'checkOut',
            '2': 'breakOut',
            '3': 'breakIn',
            '4': 'overtimeIn',
            '5': 'overtimeOut',
        }
        status = (raw_status or '').strip()
        status = code_map.get(status, status)
        if status in ('checkIn', 'breakOut', 'breakIn', 'checkOut'):
            return status

        if status == 'overtimeOut':
            return 'checkOut'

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

        if open_att.comida_in:
            return 'checkOut'

        return 'breakOut'

    def _is_valid_break_return(self, open_att, slot, punch_dt):
        """Reject out-of-order punches or double-taps that would invert break durations."""
        if not open_att.check_in or punch_dt <= open_att.check_in:
            return False
        out_dt = open_att.almuerzo_out if slot == 'almuerzo' else open_att.comida_out
        if out_dt:
            return punch_dt >= out_dt + timedelta(seconds=60)
        return punch_dt >= open_att.check_in + timedelta(minutes=15)

    def _should_stale_close_before_punch(self, employee, open_att, punch_dt, raw_status):
        """Close an old forgotten open shift before processing a newer checkIn or >16h punch."""
        if not open_att or not open_att.check_in or punch_dt <= open_att.check_in:
            return False
        elapsed_hours = (punch_dt - open_att.check_in).total_seconds() / 3600.0
        if elapsed_hours > self.MAX_OPEN_SHIFT_HOURS:
            return True
        if (raw_status or '').strip() in ('checkIn', '0'):
            sched_open = self._get_scheduled_shift_info(employee, open_att.check_in)
            if sched_open['end_utc'] and punch_dt > sched_open['end_utc'] + timedelta(hours=3):
                return True
        return False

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

        total_seconds = 0.0
        worked_seconds = 0.0
        if self.check_in and self.check_out and self.check_out >= self.check_in:
            total_seconds = (self.check_out - self.check_in).total_seconds()
            worked_seconds = max(0.0, total_seconds - break_seconds)

        return break_seconds, worked_seconds, total_seconds

    @api.depends('check_in', 'check_out', 'almuerzo_out', 'almuerzo_in', 'comida_out', 'comida_in')
    def _compute_worked_hours(self):
        super()._compute_worked_hours()
        for attendance in self:
            if attendance.check_in and attendance.check_out and attendance.check_out > attendance.check_in:
                _, worked_seconds, _ = attendance._get_attendance_duration_seconds()
                attendance.worked_hours = worked_seconds / 3600.0

    @api.depends('check_in', 'check_out', 'almuerzo_out', 'almuerzo_in', 'comida_out', 'comida_in')
    def _compute_hik_worked_hours(self):
        for attendance in self:
            if 'hik_worked_hours' not in attendance._fields:
                continue
            if attendance.check_in and attendance.check_out and attendance.check_out > attendance.check_in:
                _, worked_seconds, _ = attendance._get_attendance_duration_seconds()
                attendance.hik_worked_hours = worked_seconds / 3600.0
            else:
                attendance.hik_worked_hours = 0.0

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

    @api.depends(
        'employee_id',
        'check_in',
        'check_out',
        'worked_hours',
        'almuerzo_out',
        'almuerzo_in',
        'comida_out',
        'comida_in',
    )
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
            attendance.weekly_worked_hours = max(0.0, sum(week_recs.mapped('worked_hours')))

    def _get_approved_leaves_for_day(self, local_tz, local_in):
        """Return validated hr.leave records overlapping the local day of local_in."""
        self.ensure_one()
        if 'hr.leave' not in self.env or not self.employee_id or not local_in:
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
        'auto_closed_checkout',
        'excepcion_autorizada',
        'motivo_excepcion',
        'nota_excepcion',
        'mobile_checkin',
        'mobile_almuerzo_out',
        'mobile_almuerzo_in',
        'mobile_comida_out',
        'mobile_comida_in',
        'mobile_checkout',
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
                    first_cmp = local_first.replace(second=0, microsecond=0)
                    sched_in_cmp = local_sched_in.replace(second=0, microsecond=0)
                    if int((first_cmp - sched_in_cmp).total_seconds() // 60) > attendance.LATE_GRACE_MINUTES:
                        late_suffix = " - Llegó tarde"
                notes.append(
                    f"Sin checada de entrada (llegada detectada {local_first.strftime('%H:%M')}, "
                    f"entrada asignada {local_in.strftime('%H:%M')}){late_suffix}"
                )
            elif sched['start_utc']:
                local_sched_in = pytz.UTC.localize(sched['start_utc']).astimezone(local_tz)
                in_cmp = local_in.replace(second=0, microsecond=0)
                sched_in_cmp = local_sched_in.replace(second=0, microsecond=0)
                late_mins = int((in_cmp - sched_in_cmp).total_seconds() // 60)
                if late_mins > 0:
                    if morning_leave:
                        lv_s = pytz.UTC.localize(morning_leave.date_from).astimezone(local_tz).strftime('%H:%M')
                        lv_e = pytz.UTC.localize(morning_leave.date_to).astimezone(local_tz).strftime('%H:%M')
                        notes.append(f"Entrada autorizada: {morning_leave.holiday_status_id.name} ({lv_s} - {lv_e})")
                    elif not attendance.excepcion_autorizada and late_mins > attendance.LATE_GRACE_MINUTES:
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

            stale_close_note = False
            if attendance.check_out:
                if attendance.check_out <= attendance.check_in:
                    stale_close_note = "Sin checada de salida (cerrado con hora de entrada)"
                else:
                    for fname, label in (
                        ('comida_in', 'regreso de comida'),
                        ('comida_out', 'salida a comida'),
                        ('almuerzo_in', 'regreso de almuerzo'),
                        ('almuerzo_out', 'salida a almuerzo'),
                    ):
                        if attendance[fname] and attendance.check_out == attendance[fname]:
                            stale_close_note = f"Sin checada de salida (cerrado con {label})"
                            break
                    if not stale_close_note and attendance.auto_closed_checkout:
                        stale_close_note = "Sin checada de salida (cerrado automático con fin de turno)"

            if stale_close_note:
                notes.append(stale_close_note)
                if afternoon_leave:
                    lv_s = pytz.UTC.localize(afternoon_leave.date_from).astimezone(local_tz).strftime('%H:%M')
                    lv_e = pytz.UTC.localize(afternoon_leave.date_to).astimezone(local_tz).strftime('%H:%M')
                    notes.append(f"Permiso aprobado: {afternoon_leave.holiday_status_id.name} ({lv_s} - {lv_e})")
            elif attendance.check_out and sched['end_utc']:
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

            mobile_events = []
            if attendance.mobile_checkin:
                mobile_events.append("Entrada")
            if attendance.mobile_almuerzo_out:
                mobile_events.append("Salida almuerzo")
            if attendance.mobile_almuerzo_in:
                mobile_events.append("Regreso almuerzo")
            if attendance.mobile_comida_out:
                mobile_events.append("Salida comida")
            if attendance.mobile_comida_in:
                mobile_events.append("Regreso comida")
            if attendance.mobile_checkout:
                mobile_events.append("Salida")
            if mobile_events:
                notes.append(f"Checó en celular ({', '.join(mobile_events)})")

            attendance.observaciones = " | ".join(notes) if notes else False

    def _recompute_sibling_week_records(self, extra_weeks=None):
        """Keep weekly_worked_hours synchronized across all days of the same employee week."""
        if self.env.context.get('skip_weekly_sync'):
            return
        affected_weeks = set(extra_weeks or ())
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
        prev_weeks = set()
        if 'employee_id' in vals or 'check_in' in vals:
            for rec in self:
                if rec.employee_id and rec.check_in:
                    w_start, w_end = rec._get_week_bounds_utc(rec.employee_id, rec.check_in)
                    prev_weeks.add((rec.employee_id.id, w_start, w_end))
        write_vals = dict(vals)
        if 'check_out' in write_vals and 'auto_closed_checkout' not in write_vals:
            write_vals['auto_closed_checkout'] = False
        res = super().write(write_vals)
        trigger_fields = {
            'employee_id', 'check_in', 'check_out',
            'almuerzo_out', 'almuerzo_in', 'comida_out', 'comida_in', 'worked_hours',
        }
        if trigger_fields.intersection(write_vals.keys()):
            self._recompute_sibling_week_records(extra_weeks=prev_weeks)
        return res

    def _classify_break_slot(self, employee, punch_dt_utc):
        local_tz = self._get_employee_local_tz(employee)
        local_dt = pytz.UTC.localize(punch_dt_utc).astimezone(local_tz)
        punch_hour = local_dt.hour + local_dt.minute / 60.0 + local_dt.second / 3600.0

        calendar = self._hik_get_employee_calendar(employee)
        if (
            (self._calendar_has_overnight_shift(calendar) and (punch_hour >= 19.0 or punch_hour < 6.5))
            or punch_hour >= 19.5
            or punch_hour < 5.5
        ):
            return 'comida'

        day_lines = self._get_calendar_day_lines(calendar, local_dt.date())
        day_lunch = day_lines.filtered(lambda l: l.day_period == 'lunch')
        if not day_lunch and calendar:
            day_lunch = calendar.attendance_ids.filtered(
                lambda l: not l.display_type and l.hour_to > l.hour_from and l.day_period == 'lunch'
            )
        daytime_breaks = day_lunch.filtered(lambda l: 6.5 <= l.hour_from < 19.0)

        if daytime_breaks:
            almuerzo_slots = daytime_breaks.filtered(
                lambda l: 'almuerzo' in (l.name or '').lower() or l.hour_from < 12.5
            )
            comida_slots = daytime_breaks - almuerzo_slots

            if almuerzo_slots and comida_slots:
                alm_mid = sum((l.hour_from + l.hour_to) / 2.0 for l in almuerzo_slots) / len(almuerzo_slots)
                com_mid = sum((l.hour_from + l.hour_to) / 2.0 for l in comida_slots) / len(comida_slots)
                cutoff = (alm_mid + com_mid) / 2.0
                return 'almuerzo' if punch_hour < cutoff else 'comida'

            if not almuerzo_slots and comida_slots:
                return 'almuerzo' if punch_hour < 11.5 else 'comida'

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
            safe_start = prev_att.check_out + timedelta(seconds=1)
            checkin_val = safe_start if safe_start <= punch_dt else punch_dt

        return {
            'employee_id': employee.id,
            'check_in': checkin_val,
            'missing_checkin_punch': punch_dt,
        }

    def _safe_attendance_write(self, attendance, vals, is_stale_close=False):
        """Write attendance fields inside a savepoint so locked work entries do not abort the batch."""
        if not attendance or not vals:
            return False

        write_vals = dict(vals)
        if is_stale_close:
            write_vals.setdefault('auto_closed_checkout', True)
        if 'check_out' in write_vals and write_vals['check_out'] and attendance.check_in:
            if write_vals['check_out'] < attendance.check_in:
                if is_stale_close:
                    write_vals['check_out'] = attendance.check_in
                else:
                    _logger.warning(
                        "Se omitió escritura en hr.attendance %s (empleado %s): check_out %s < check_in %s",
                        attendance.id,
                        attendance.employee_id.id,
                        write_vals['check_out'],
                        attendance.check_in,
                    )
                    return False

        try:
            with self.env.cr.savepoint():
                attendance.write(write_vals)
            return True
        except Exception as exc:
            _logger.warning(
                "Error al actualizar hr.attendance %s (empleado %s, stale_close=%s, vals=%s): %s",
                attendance.id,
                attendance.employee_id.id,
                is_stale_close,
                write_vals,
                exc,
            )
            return False

    @api.model
    def _process_hikvision_punch(self, employee, punch_dt, status, is_mobile=False, return_outcome=False):
        """Process one punch onto a single attendance row per shift.

        When return_outcome=True, returns (record, outcome) where outcome is
        'created', 'updated', or 'skipped'.
        """
        def _ret(rec, outcome):
            return (rec, outcome) if return_outcome else rec

        open_att = self.search([
            ('employee_id', '=', employee.id),
            ('check_out', '=', False),
        ], order='check_in desc', limit=1)

        if open_att and self._should_stale_close_before_punch(employee, open_att, punch_dt, status):
            fallback_out = open_att._get_stale_fallback_checkout(upper_bound_utc=punch_dt - timedelta(seconds=1))
            if self._safe_attendance_write(open_att, {'check_out': fallback_out}, is_stale_close=True):
                open_att = self.env['hr.attendance']
            else:
                return _ret(open_att, 'skipped')

        if open_att and punch_dt < open_att.check_in:
            return _ret(open_att, 'skipped')

        status = self._resolve_unlabeled_status(employee, open_att, punch_dt, status)

        if not open_att:
            covering_closed = self.sudo().search([
                ('employee_id', '=', employee.id),
                ('check_out', '!=', False),
                ('check_in', '<=', punch_dt + timedelta(minutes=15)),
                ('check_out', '>=', punch_dt - timedelta(minutes=15)),
            ], order='check_out desc', limit=1)
            if covering_closed:
                return _ret(covering_closed, 'skipped')

        if status == 'checkIn':
            if not open_att:
                vals = {
                    'employee_id': employee.id,
                    'check_in': punch_dt,
                }
                if is_mobile:
                    vals['mobile_checkin'] = True
                return _ret(self.create(vals), 'created')
            if open_att.almuerzo_out and not open_att.almuerzo_in and not (open_att.comida_out and not open_att.comida_in):
                if not self._is_valid_break_return(open_att, 'almuerzo', punch_dt):
                    return _ret(open_att, 'skipped')
                vals = {'almuerzo_in': punch_dt}
                if is_mobile:
                    vals['mobile_almuerzo_in'] = True
                ok = self._safe_attendance_write(open_att, vals)
                return _ret(open_att, 'updated' if ok else 'skipped')
            elif open_att.comida_out and not open_att.comida_in:
                if not self._is_valid_break_return(open_att, 'comida', punch_dt):
                    return _ret(open_att, 'skipped')
                vals = {'comida_in': punch_dt}
                if is_mobile:
                    vals['mobile_comida_in'] = True
                ok = self._safe_attendance_write(open_att, vals)
                return _ret(open_att, 'updated' if ok else 'skipped')
            return _ret(open_att, 'skipped')

        if status == 'breakOut':
            created = False
            if not open_att:
                open_att = self.create(self._build_missing_checkin_vals(employee, punch_dt))
                created = True
            elif punch_dt < open_att.check_in + timedelta(minutes=2):
                return _ret(open_att, 'skipped')
            slot = self._classify_break_slot(employee, punch_dt)
            ok = False
            if slot == 'almuerzo':
                if not open_att.almuerzo_out:
                    vals = {'almuerzo_out': punch_dt}
                    if is_mobile:
                        vals['mobile_almuerzo_out'] = True
                    ok = self._safe_attendance_write(open_att, vals)
                elif not open_att.comida_out and punch_dt > (open_att.almuerzo_in or open_att.almuerzo_out):
                    vals = {'comida_out': punch_dt}
                    if is_mobile:
                        vals['mobile_comida_out'] = True
                    ok = self._safe_attendance_write(open_att, vals)
            else:
                if not open_att.comida_out:
                    vals = {'comida_out': punch_dt}
                    if is_mobile:
                        vals['mobile_comida_out'] = True
                    ok = self._safe_attendance_write(open_att, vals)
                elif not open_att.almuerzo_out and punch_dt > (open_att.comida_in or open_att.comida_out):
                    ok = self._safe_attendance_write(open_att, {
                        'almuerzo_out': open_att.comida_out,
                        'almuerzo_in': open_att.comida_in,
                        'mobile_almuerzo_out': open_att.mobile_comida_out,
                        'mobile_almuerzo_in': open_att.mobile_comida_in,
                        'comida_out': punch_dt,
                        'comida_in': False,
                        'mobile_comida_out': bool(is_mobile),
                        'mobile_comida_in': False,
                    })
            return _ret(open_att, 'created' if created else ('updated' if ok else 'skipped'))

        if status == 'breakIn':
            if not open_att:
                return _ret(self.create(self._build_missing_checkin_vals(employee, punch_dt)), 'created')
            ok = False
            if open_att.almuerzo_out and not open_att.almuerzo_in and not (open_att.comida_out and not open_att.comida_in):
                if not self._is_valid_break_return(open_att, 'almuerzo', punch_dt):
                    return _ret(open_att, 'skipped')
                vals = {'almuerzo_in': punch_dt}
                if is_mobile:
                    vals['mobile_almuerzo_in'] = True
                ok = self._safe_attendance_write(open_att, vals)
            elif open_att.comida_out and not open_att.comida_in:
                if not self._is_valid_break_return(open_att, 'comida', punch_dt):
                    return _ret(open_att, 'skipped')
                vals = {'comida_in': punch_dt}
                if is_mobile:
                    vals['mobile_comida_in'] = True
                ok = self._safe_attendance_write(open_att, vals)
            else:
                slot = self._classify_break_slot(employee, punch_dt)
                if slot == 'almuerzo' and not open_att.almuerzo_in:
                    if not self._is_valid_break_return(open_att, 'almuerzo', punch_dt):
                        return _ret(open_att, 'skipped')
                    vals = {'almuerzo_in': punch_dt}
                    if is_mobile:
                        vals['mobile_almuerzo_in'] = True
                    ok = self._safe_attendance_write(open_att, vals)
                elif slot == 'comida' and not open_att.comida_in:
                    if not self._is_valid_break_return(open_att, 'comida', punch_dt):
                        return _ret(open_att, 'skipped')
                    vals = {'comida_in': punch_dt}
                    if is_mobile:
                        vals['mobile_comida_in'] = True
                    ok = self._safe_attendance_write(open_att, vals)
            return _ret(open_att, 'updated' if ok else 'skipped')

        if status == 'checkOut':
            if open_att:
                elapsed_secs = (punch_dt - open_att.check_in).total_seconds()
                if elapsed_secs < 180:
                    return _ret(open_att, 'skipped')
                if open_att.wrong_checkout_as_checkin and elapsed_secs < 2700:
                    return _ret(open_att, 'skipped')
                if punch_dt >= open_att.check_in:
                    vals = {'check_out': punch_dt}
                    if is_mobile:
                        vals['mobile_checkout'] = True
                    ok = self._safe_attendance_write(open_att, vals)
                    return _ret(open_att, 'updated' if ok else 'skipped')
                return _ret(open_att, 'skipped')
            if self._is_shift_arrival_window(employee, punch_dt):
                vals = {
                    'employee_id': employee.id,
                    'check_in': punch_dt,
                    'wrong_checkout_as_checkin': True,
                }
                if is_mobile:
                    vals['mobile_checkin'] = True
                return _ret(self.create(vals), 'created')
            vals = self._build_missing_checkin_vals(employee, punch_dt)
            vals['check_out'] = punch_dt
            if is_mobile:
                vals['mobile_checkout'] = True
            return _ret(self.create(vals), 'created')

        return _ret(open_att or self.env['hr.attendance'], 'skipped')

    def _get_stale_fallback_checkout(self, upper_bound_utc=None):
        """Return scheduled shift end for stale open-shift closure (capped to avoid overlaps)."""
        self.ensure_one()
        punches = [
            dt for dt in (
                self.check_in,
                self.almuerzo_out,
                self.almuerzo_in,
                self.comida_out,
                self.comida_in,
            ) if dt
        ]
        last_punch = max(punches) if punches else self.check_in
        if not self.check_in:
            return last_punch

        candidate = last_punch
        if self.employee_id:
            sched = self._get_scheduled_shift_info(self.employee_id, self.check_in)
            sched_end = sched.get('end_utc')
            if sched_end and sched_end > self.check_in:
                candidate = max(sched_end, last_punch)

        max_end = max(self.check_in + timedelta(hours=14), last_punch)
        candidate = min(candidate, max_end)

        bound = upper_bound_utc
        if self.employee_id:
            domain = [
                ('employee_id', '=', self.employee_id.id),
                ('check_in', '>', self.check_in),
            ]
            if isinstance(self.id, int):
                domain.append(('id', '!=', self.id))
            next_att = self.sudo().search(domain, order='check_in asc', limit=1)
            if next_att:
                next_bound = next_att.check_in - timedelta(seconds=1)
                bound = min(bound, next_bound) if bound else next_bound

        if bound and candidate > bound:
            candidate = bound

        return max(self.check_in, candidate)

    @api.model
    def _cron_close_stale_attendances(self, max_open_hours=None):
        """Versioned replacement for DB server action 1393 (cron 82)."""
        hours = self.MAX_OPEN_SHIFT_HOURS if max_open_hours is None else float(max_open_hours)
        now_utc = fields.Datetime.now()
        cutoff = now_utc - timedelta(hours=hours)
        open_atts = self.sudo().search([
            ('check_out', '=', False),
            ('check_in', '<=', cutoff),
        ], order='check_in asc')
        if not open_atts:
            return 0

        locked_ids = set()
        if 'hr.work.entry' in self.env and 'attendance_id' in self.env['hr.work.entry']._fields:
            locked_ids = set(
                self.env['hr.work.entry'].sudo().search([
                    ('attendance_id', 'in', open_atts.ids),
                    ('state', '=', 'validated'),
                ]).mapped('attendance_id').ids
            )

        closed_count = 0
        for att in open_atts:
            if att.id in locked_ids:
                continue
            fallback_out = att._get_stale_fallback_checkout(upper_bound_utc=now_utc - timedelta(seconds=1))
            if self._safe_attendance_write(att, {'check_out': fallback_out}, is_stale_close=True):
                closed_count += 1
        _logger.info(
            "Hikvision stale close: %s closed (cutoff=%s, skipped_locked=%s).",
            closed_count, cutoff, len(locked_ids),
        )
        return closed_count


class HrLeave(models.Model):
    _inherit = 'hr.leave'

    def write(self, vals):
        res = super().write(vals)
        should_refresh = (
            vals.get('state') in ('validate', 'refuse', 'cancel')
            or any(k in vals for k in ('date_from', 'date_to'))
        )
        if should_refresh and 'hr.attendance' in self.env:
            Attendance = self.env['hr.attendance'].sudo()
            for leave in self:
                if leave.employee_id and leave.date_from and leave.date_to:
                    atts = Attendance.search([
                        ('employee_id', '=', leave.employee_id.id),
                        ('check_in', '>=', leave.date_from - timedelta(days=1)),
                        ('check_in', '<=', leave.date_to + timedelta(days=1)),
                    ])
                    if atts:
                        with self.env.protecting([atts._fields['observaciones']], atts):
                            atts._compute_observaciones()
                        atts.flush_recordset(['observaciones'])
        return res
