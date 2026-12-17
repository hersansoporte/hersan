# -*- coding: utf-8 -*-
################################################################################
#
#    Cybrosys Technologies Pvt. Ltd.
#
#    Copyright (C) 2026-TODAY Cybrosys Technologies(<https://www.cybrosys.com>).
#    Author: Cybrosys Techno Solutions (odoo@cybrosys.com)
#
#    You can modify it under the terms of the GNU AFFERO
#    GENERAL PUBLIC LICENSE (AGPL v3), Version 3.
#
################################################################################
from odoo import fields, models


class HrAttendance(models.Model):
    """Extends Odoo attendance with Hikvision core fields.

    Break fields, mobile_* flags, and _compute_hik_worked_hours live in hikvision_logs.py
    to keep a single definition across the module.
    """
    _inherit = 'hr.attendance'

    hik_worked_hours = fields.Float(
        string='Worked Hours',
        compute='_compute_hik_worked_hours',
        store=True,
        help='Net worked hours calculated from check-in, check-out, and breaks.'
    )
    adjustment_approval_id = fields.Many2one(
        'attendance.approval',
        string='Adjustment Approval',
        help='Attendance record created from approval adjustment'
    )
