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
from datetime import datetime, time
import pytz

from odoo import api, fields, models


class HrEmployee(models.Model):
    """Extends employee with Hikvision integration and attendance tracking."""
    _inherit = 'hr.employee'

    hikvision_number = fields.Char(
        string='Hikvision ID',
        help="Unique employee identifier used for Hikvision device integration."
    )

    attendance_date = fields.Date(
        string='Attendance Date',
        default=fields.Date.context_today,
        help="Select a date to view the employee's attendance records and total worked hours."
    )

    daily_attendance_ids = fields.One2many(
        'hr.attendance',
        'employee_id',
        string='Daily Attendance',
        compute='_compute_daily_attendance_ids',
        help="Attendance records for the selected date."
    )

    total_attendance_hours = fields.Float(
        string='Total Hours (Selected Date)',
        compute='_compute_total_attendance_hours',
        help="Total number of hours worked by the employee on the selected date."
    )

    pending_approval_count = fields.Integer(
        string='Pending Approvals',
        compute='_compute_pending_approval_count',
        help="Number of attendance approval requests waiting for approval."
    )

    def _get_employee_local_tz(self, employee):
        contract = getattr(employee, 'contract_id', False)
        calendar = (contract and contract.resource_calendar_id) or employee.resource_calendar_id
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

    @api.depends('attendance_date')
    def _compute_daily_attendance_ids(self):
        """Get attendance records for selected date in employee local timezone."""
        for employee in self:
            if not isinstance(employee.id, int):
                employee.daily_attendance_ids = self.env['hr.attendance']
                continue
            target_date = employee.attendance_date or fields.Date.context_today(employee)
            local_tz = self._get_employee_local_tz(employee)
            start_utc = local_tz.localize(
                datetime.combine(target_date, time.min)
            ).astimezone(pytz.UTC).replace(tzinfo=None)
            end_utc = local_tz.localize(
                datetime.combine(target_date, time.max)
            ).astimezone(pytz.UTC).replace(tzinfo=None)

            employee.daily_attendance_ids = self.env['hr.attendance'].search([
                ('employee_id', '=', employee.id),
                ('check_in', '>=', start_utc),
                ('check_in', '<=', end_utc),
            ], order='check_in asc')

    @api.depends(
        'attendance_date',
        'daily_attendance_ids',
        'daily_attendance_ids.worked_hours',
        'daily_attendance_ids.hik_worked_hours',
    )
    def _compute_total_attendance_hours(self):
        """Calculate total net hours worked on selected date."""
        for employee in self:
            total_hours = 0.0
            for attendance in employee.daily_attendance_ids:
                if attendance.check_in and attendance.check_out and attendance.check_out > attendance.check_in:
                    total_hours += (attendance.hik_worked_hours or attendance.worked_hours or 0.0)
            employee.total_attendance_hours = total_hours

    def _compute_pending_approval_count(self):
        """Count pending attendance approval requests."""
        for employee in self:
            if not isinstance(employee.id, int):
                employee.pending_approval_count = 0
                continue
            employee.pending_approval_count = self.env['attendance.approval'].search_count([
                ('employee_id', '=', employee.id),
                ('state', '=', 'submitted'),
            ])
