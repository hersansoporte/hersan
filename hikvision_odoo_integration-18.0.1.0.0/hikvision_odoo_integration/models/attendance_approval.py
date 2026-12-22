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
from datetime import date, datetime, time as dt_time, timedelta
import logging

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

_logger = logging.getLogger(__name__)


class AttendanceApproval(models.Model):
    """
    Manages attendance approval requests for employees with insufficient work hours.
    Handles creation, submission, approval, rejection, email notifications, and cron automation.
    """
    _name = 'attendance.approval'
    _description = 'Attendance Approval'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _rec_name = 'employee_id'

    employee_id = fields.Many2one(
        comodel_name='hr.employee',
        string='Employee',
        required=True,
        readonly=True,
        help="Employee for whom the attendance approval request is created."
    )

    date = fields.Date(
        string='Date',
        required=True,
        readonly=True,
        help="Date for which the attendance hours are evaluated."
    )

    total_hours = fields.Float(
        string='Total Hours',
        compute='_compute_total_hours',
        store=True,
        help="Total number of worked hours calculated for the selected date."
    )

    minimum_hours = fields.Float(
        string='Minimum Hours',
        default=lambda self: self._get_default_minimum_hours(),
        readonly=True,
        help="Minimum required working hours configured in system settings."
    )

    reason = fields.Text(
        string='Reason',
        tracking=True,
        help="Reason provided by the employee for insufficient working hours."
    )

    state = fields.Selection(
        selection=[
            ('draft', 'Draft'),
            ('submitted', 'Submitted'),
            ('approved', 'Approved'),
            ('rejected', 'Rejected'),
        ],
        string='Status',
        default='draft',
        required=True,
        tracking=True,
        help="Current state of the attendance approval request."
    )

    rejected_reason = fields.Text(
        string='Rejected Reason',
        tracking=True,
        help="Reason provided by the HR manager when rejecting the request."
    )

    notification_sent = fields.Boolean(
        string='Notification Sent',
        default=False,
        readonly=True,
        copy=False,
        help="Prevents duplicate shortfall notification emails across cron executions."
    )

    active = fields.Boolean(default=True)

    @api.constrains('date')
    def _check_date(self):
        """Validate that the date field is not empty."""
        for record in self:
            if not record.date:
                raise ValidationError(_('The date field cannot be empty.'))

    def _get_default_minimum_hours(self):
        raw_val = self.env['ir.config_parameter'].sudo().get_param(
            'hikvision_odoo_integration.minimum_working_hours', '8.0'
        )
        try:
            return float(raw_val)
        except (ValueError, TypeError):
            return 8.0

    def _get_employee_calendar(self, employee):
        contract = getattr(employee, 'contract_id', False)
        return (contract and contract.resource_calendar_id) or employee.resource_calendar_id

    def _get_calendar_week_type(self, calendar, target_date):
        """Return '0' or '1' for 2-week rotating calendars honoring Hikvision parity config."""
        if not calendar or not getattr(calendar, 'two_weeks_calendar', False):
            return False
        raw_week = int(self.env['resource.calendar.attendance'].get_week_type(target_date))
        invert = str(
            self.env['ir.config_parameter'].sudo().get_param(
                'hikvision_odoo_integration.invert_two_weeks_parity', 'False'
            )
        ).lower() in ('true', '1', 'yes')
        return str(1 - raw_week if invert else raw_week)

    def _get_day_bounds_utc(self, employee, target_date):
        calendar = self._get_employee_calendar(employee) if employee else False
        tz_name = (
            (employee and employee.tz)
            or (calendar and calendar.tz)
            or self.env.user.tz
            or 'America/Mexico_City'
        )
        try:
            local_tz = pytz.timezone(tz_name)
        except pytz.UnknownTimeZoneError:
            local_tz = pytz.timezone('America/Mexico_City')
        start_utc = local_tz.localize(
            datetime.combine(target_date, dt_time.min)
        ).astimezone(pytz.UTC).replace(tzinfo=None)
        end_utc = local_tz.localize(
            datetime.combine(target_date, dt_time.max)
        ).astimezone(pytz.UTC).replace(tzinfo=None)
        return start_utc, end_utc

    @api.depends('employee_id', 'date')
    def _compute_total_hours(self):
        """Compute total net hours worked by the employee on the selected local date."""
        for record in self:
            if not record.employee_id or not record.date or not isinstance(record.date, date):
                record.total_hours = 0.0
                continue
            start_utc, end_utc = record._get_day_bounds_utc(record.employee_id, record.date)
            attendances = self.env['hr.attendance'].search([
                ('employee_id', '=', record.employee_id.id),
                ('check_in', '>=', start_utc),
                ('check_in', '<=', end_utc),
                ('adjustment_approval_id', '=', False),
            ])
            record.total_hours = sum((a.hik_worked_hours or 0.0) for a in attendances)

    def action_submit(self):
        """Submit attendance approval request to HR managers."""
        self.ensure_one()
        if self.state != 'draft':
            raise UserError(_('Only draft requests can be submitted.'))
        if not self.reason:
            raise UserError(_('Please provide a reason before submitting.'))
        self.write({'state': 'submitted'})
        hr_group = self.env.ref('hr.group_hr_manager', raise_if_not_found=False)
        hr_managers = hr_group.users if hr_group else self.env['res.users']
        for manager in hr_managers:
            self.activity_schedule(
                'mail.mail_activity_data_todo',
                note=_('Attendance approval request from %s for %s requires your review.') % (
                    self.employee_id.name, self.date
                ),
                user_id=manager.id,
            )

    def action_approve(self):
        """Approve attendance request (HR managers only)."""
        self.ensure_one()
        if not self.env.user.has_group('hr.group_hr_manager'):
            raise AccessError(_('Only HR managers can approve attendance requests.'))

        self.write({'state': 'approved'})
        self.message_post(body=_('Attendance approval approved by %s.') % self.env.user.name)
        self._send_approval_email()

    def action_reject(self):
        """Open rejection wizard (HR managers only)."""
        self.ensure_one()
        if not self.env.user.has_group('hr.group_hr_manager'):
            raise AccessError(_('Only HR managers can reject attendance requests.'))

        return {
            'name': _('Reject Attendance Approval'),
            'type': 'ir.actions.act_window',
            'res_model': 'attendance.rejection.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_approval_id': self.id,
            },
        }

    def _send_approval_email(self):
        """Send approval email to the employee."""
        self.ensure_one()
        if not self.employee_id.work_email:
            return

        template = self.env.ref(
            'hikvision_odoo_integration.email_template_attendance_approved',
            raise_if_not_found=False,
        )
        if template:
            template.send_mail(self.id, force_send=True)

    def _send_rejection_email(self):
        """Send rejection email to the employee."""
        self.ensure_one()
        if not self.employee_id.work_email:
            return

        template = self.env.ref(
            'hikvision_odoo_integration.email_template_attendance_rejected',
            raise_if_not_found=False,
        )
        if template:
            template.send_mail(self.id, force_send=True)

    def _get_expected_daily_hours(self, employee, target_date, fallback_hours):
        """Return expected working hours for target_date (handling overnight shifts cleanly)."""
        calendar = self._get_employee_calendar(employee)
        if not calendar or not calendar.attendance_ids:
            return fallback_hours

        def _day_lines(d):
            dow = str(d.weekday())
            ls = calendar.attendance_ids.filtered(
                lambda l: not l.display_type and l.dayofweek == dow and l.hour_to > l.hour_from
            )
            if getattr(calendar, 'two_weeks_calendar', False):
                wt = self._get_calendar_week_type(calendar, d)
                ls = ls.filtered(lambda l: not l.week_type or l.week_type == wt)
            return ls

        today_lines = _day_lines(target_date)
        evening_work = today_lines.filtered(
            lambda l: l.day_period != 'lunch' and l.hour_from >= 17.0 and l.hour_to >= 23.0
        )
        next_morning_work = _day_lines(target_date + timedelta(days=1)).filtered(
            lambda l: l.day_period != 'lunch' and l.hour_from < 4.0 and l.hour_to <= 12.0
        )
        if evening_work and next_morning_work:
            return sum((l.hour_to - l.hour_from) for l in evening_work) + sum(
                (l.hour_to - l.hour_from) for l in next_morning_work
            )

        prev_evening = _day_lines(target_date - timedelta(days=1)).filtered(
            lambda l: l.day_period != 'lunch' and l.hour_from >= 17.0 and l.hour_to >= 23.0
        )
        work_lines = today_lines.filtered(
            lambda l: (
                l.day_period != 'lunch'
                and not (l.hour_from >= 17.0 and l.hour_to >= 23.0)
                and not (prev_evening and l.hour_from < 4.0)
            )
        )
        if not work_lines:
            return 0.0
        return sum((l.hour_to - l.hour_from) for l in work_lines)

    @api.model
    def cron_check_attendance_approvals(self):
        """Create draft approval requests for employees below expected daily hours."""
        params = self.env['ir.config_parameter'].sudo()
        enable_hr_approval = str(
            params.get_param('hikvision_odoo_integration.enable_hr_approval', 'False')
        ).lower() in ('true', '1', 'yes')
        if not enable_hr_approval:
            return False

        default_min_hours = self._get_default_minimum_hours()

        tz_name = self.env.user.tz or 'America/Mexico_City'
        try:
            default_tz = pytz.timezone(tz_name)
        except pytz.UnknownTimeZoneError:
            default_tz = pytz.timezone('America/Mexico_City')

        employees = self.env['hr.employee'].search([])
        for employee in employees:
            calendar = self._get_employee_calendar(employee)
            emp_tz_name = employee.tz or (calendar and calendar.tz) or tz_name
            try:
                emp_tz = pytz.timezone(emp_tz_name)
            except pytz.UnknownTimeZoneError:
                emp_tz = default_tz

            today = datetime.now(emp_tz).date()
            existing_approval = self.search([
                ('employee_id', '=', employee.id),
                ('date', '=', today),
            ], limit=1)
            if existing_approval:
                continue

            start_utc, end_utc = self._get_day_bounds_utc(employee, today)
            attendances = self.env['hr.attendance'].search([
                ('employee_id', '=', employee.id),
                ('check_in', '>=', start_utc),
                ('check_in', '<=', end_utc),
                ('adjustment_approval_id', '=', False),
            ])
            if not attendances or not all(a.check_out for a in attendances):
                continue

            min_hours = self._get_expected_daily_hours(employee, today, default_min_hours)
            total_hours = sum((a.hik_worked_hours or 0.0) for a in attendances)
            if min_hours > 0.0 and total_hours < min_hours:
                approval = self.create({
                    'employee_id': employee.id,
                    'date': today,
                    'minimum_hours': min_hours,
                })
                approval._send_notification_later(force_send=False)
        return True

    def _send_notification_later(self, force_send=False):
        """Queue or send shortfall notification email once per draft approval request."""
        self.ensure_one()
        if self.state != 'draft':
            return False
        if self.notification_sent or not self.employee_id.work_email:
            return False

        template = self.env.ref(
            'hikvision_odoo_integration.email_template_attendance_approval_request',
            raise_if_not_found=False,
        )
        if not template:
            _logger.warning(
                "Missing email template hikvision_odoo_integration.email_template_attendance_approval_request"
            )
            return False

        template.send_mail(self.id, force_send=force_send)
        self.write({'notification_sent': True})
        return True

    @api.model
    def _cron_send_notifications(self):
        """Create new shortfall approvals and send pending draft notifications once."""
        self.cron_check_attendance_approvals()
        approvals = self.search([
            ('state', '=', 'draft'),
            ('notification_sent', '=', False),
        ])
        queued_any = False
        for approval in approvals:
            approval._compute_total_hours()
            if approval.total_hours < approval.minimum_hours and approval.employee_id.work_email:
                existing_mail = self.env['mail.mail'].sudo().search([
                    ('model', '=', 'attendance.approval'),
                    ('res_id', '=', approval.id),
                    ('state', 'in', ('draft', 'outgoing', 'sent')),
                ], limit=1)
                if existing_mail:
                    approval.write({'notification_sent': True})
                    continue
                if approval._send_notification_later(force_send=False):
                    queued_any = True

        has_outgoing = bool(self.env['mail.mail'].sudo().search_count([
            ('model', '=', 'attendance.approval'),
            ('state', '=', 'outgoing'),
        ], limit=1))
        if queued_any or has_outgoing:
            self.env['mail.mail'].sudo().process_email_queue()
        return True
