from datetime import datetime, time, timedelta
from odoo import Command, models


class HrContract(models.Model):
    _inherit = "hr.contract"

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
