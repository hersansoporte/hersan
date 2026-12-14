from datetime import datetime, time, timedelta
from odoo import Command, fields, models
from odoo.exceptions import ValidationError
from odoo.addons.hr_holidays_contract.models.hr_contract import HrContract as HolidaysHrContract


class HrContract(models.Model):
    _inherit = "hr.contract"

    def write(self, vals):
        """Evita que el cambio de horario recalcule ausencias historicas ya cerradas."""
        if "resource_calendar_id" in vals:
            cal_val = {"resource_calendar_id": vals["resource_calendar_id"]}
            other_vals = {k: v for k, v in vals.items() if k != "resource_calendar_id"}

            # Escribe el nuevo calendario saltando el recalculo retroactivo de ausencias pasadas
            res = super(HolidaysHrContract, self).write(cal_val)
            if other_vals:
                # Evita que date_start/date_end enviados sin cambios reales por el formulario disparen hr_holidays_contract
                clean_other = dict(other_vals)
                for d_field in ("date_start", "date_end"):
                    if d_field in clean_other and all(
                        (c[d_field] or False) == (clean_other[d_field] or False) for c in self
                    ):
                        clean_other.pop(d_field)
                if clean_other:
                    res = super().write(clean_other) and res

            # Sincroniza calendario solo en ausencias futuras sin bloquear por saldos historicos
            today_start = datetime.combine(fields.Date.context_today(self), time.min)
            Leave = self.env["hr.leave"].sudo()
            for contract in self.filtered(lambda c: c.employee_id and c.resource_calendar_id):
                future_leaves = Leave.search(
                    [
                        ("employee_id", "=", contract.employee_id.id),
                        ("state", "!=", "refuse"),
                        ("date_from", ">=", today_start),
                    ]
                )
                for leave in future_leaves:
                    if leave.resource_calendar_id != contract.resource_calendar_id:
                        try:
                            with self.env.cr.savepoint():
                                leave.with_context(
                                    leave_skip_date_check=True,
                                    leave_skip_state_check=True,
                                ).write({"resource_calendar_id": contract.resource_calendar_id.id})
                                if not leave.request_unit_hours:
                                    leave.with_context(
                                        leave_skip_date_check=True,
                                        leave_skip_state_check=True,
                                    )._compute_date_from_to()
                        except ValidationError:
                            pass

            self._regenerate_work_entries_by_calendar()
            return res

        return super().write(vals)

    def _regenerate_work_entries_by_calendar(self):
        """Regenerate unvalidated work entries cleanly when resource_calendar_id changes."""
        WorkEntry = self.env["hr.work.entry"].sudo()
        wizard = self.env["hr.work.entry.regeneration.wizard"]

        for contract in self.filtered(lambda c: c.employee_id and c.state == "open"):
            last_validated = WorkEntry.search(
                [
                    ("employee_id", "=", contract.employee_id.id),
                    ("state", "=", "validated"),
                ],
                order="date_stop desc",
                limit=1,
            )
            min_start = False
            if last_validated and last_validated.date_stop:
                safe_date = last_validated.date_stop.date() + timedelta(days=1)
                min_start = datetime.combine(safe_date, time.min)

            domain = [
                ("employee_id", "=", contract.employee_id.id),
                ("state", "in", ("draft", "conflict")),
            ]
            if min_start:
                domain.append(("date_start", ">=", min_start))

            work_entries = WorkEntry.search(domain, order="date_start asc")
            if not work_entries:
                continue

            date_from = work_entries[0].date_start.date()
            date_to = work_entries[-1].date_stop.date()
            if date_from > date_to:
                continue

            # Limpiar duplicados/conflictos no validados antes de regenerar el nuevo horario
            work_entries.unlink()

            wizard.create(
                {
                    "employee_ids": [Command.set(contract.employee_id.ids)],
                    "date_from": date_from,
                    "date_to": date_to,
                }
            ).regenerate_work_entries()
