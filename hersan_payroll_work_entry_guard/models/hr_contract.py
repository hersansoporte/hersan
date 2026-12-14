from datetime import datetime, time, timedelta
from odoo import Command, fields, models
from odoo.addons.hr_holidays_contract.models.hr_contract import HrContract as HolidaysHrContract


class HrContract(models.Model):
    _inherit = "hr.contract"

    def write(self, vals):
        """Evita que el cambio de horario recalcule ausencias historicas ya cerradas."""
        if (
            "resource_calendar_id" in vals
            and not any(k in vals for k in ("date_start", "date_end", "state"))
        ):
            today_start = datetime.combine(fields.Date.context_today(self), time.min)
            Leave = self.env["hr.leave"].sudo()

            contracts_future_leaves = self.browse()
            contracts_past_only = self.browse()

            for contract in self:
                has_future_leave = bool(
                    contract.employee_id
                    and Leave.search_count(
                        [
                            ("employee_id", "=", contract.employee_id.id),
                            ("state", "!=", "refuse"),
                            ("date_to", ">=", today_start),
                        ]
                    )
                )
                if has_future_leave:
                    contracts_future_leaves |= contract
                else:
                    contracts_past_only |= contract

            res = True
            if contracts_future_leaves:
                res = super(HrContract, contracts_future_leaves).write(vals)

            if contracts_past_only:
                cal_val = {"resource_calendar_id": vals["resource_calendar_id"]}
                other_vals = {k: v for k, v in vals.items() if k != "resource_calendar_id"}

                # Escribe el nuevo calendario saltando el recalculo de ausencias pasadas
                res = super(HolidaysHrContract, contracts_past_only).write(cal_val) and res
                if other_vals:
                    res = super(HrContract, contracts_past_only).write(other_vals) and res

                contracts_past_only._regenerate_work_entries_by_calendar()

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
