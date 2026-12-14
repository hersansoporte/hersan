from datetime import datetime, time
from odoo import fields, models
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
        """Regenera entradas no validadas forzando el nuevo horario sin tocar periodos cerrados."""
        WorkEntry = self.env["hr.work.entry"].sudo()
        today_start = datetime.combine(fields.Date.context_today(self), time.min)

        for contract in self.filtered(lambda c: c.employee_id and c.state == "open"):
            last_past_validated = WorkEntry.search(
                [
                    ("employee_id", "=", contract.employee_id.id),
                    ("state", "=", "validated"),
                    ("date_stop", "!=", False),
                    ("date_start", "<=", today_start),
                ],
                order="date_stop desc",
                limit=1,
            )
            min_start = last_past_validated.date_stop if last_past_validated else False

            domain = [
                ("employee_id", "=", contract.employee_id.id),
                ("state", "in", ("draft", "conflict")),
                ("date_start", "!=", False),
                ("date_stop", "!=", False),
            ]
            if min_start:
                domain.append(("date_start", ">=", min_start))

            work_entries = WorkEntry.search(domain, order="date_start asc")

            starts = []
            stops = []
            if work_entries:
                starts.append(work_entries[0].date_start)
                stops.append(max(w.date_stop for w in work_entries))

            fallback_from = min_start or max(
                today_start,
                datetime.combine(contract.date_start, time.min),
            )
            if contract.date_generated_to and contract.date_generated_to > fallback_from:
                starts.append(fallback_from)
                stops.append(contract.date_generated_to)

            if not starts or not stops:
                continue

            gen_from = min(starts)
            gen_to = max(stops)
            if contract.date_end:
                contract_end_dt = datetime.combine(contract.date_end, time.max)
                if gen_to > contract_end_dt:
                    gen_to = contract_end_dt
            if gen_from >= gen_to:
                continue

            # Eliminar borradores/conflictos abiertos en el rango antes de regenerar
            if work_entries:
                work_entries.unlink()

            # Dividir el rango alrededor de cualquier entrada ya validada
            validated_in_range = WorkEntry.search(
                [
                    ("employee_id", "=", contract.employee_id.id),
                    ("state", "=", "validated"),
                    ("date_stop", ">", gen_from),
                    ("date_start", "<", gen_to),
                ],
                order="date_start asc",
            )

            cursor = gen_from
            intervals = []
            for v in validated_in_range:
                if v.date_start > cursor:
                    intervals.append((cursor, v.date_start))
                if v.date_stop > cursor:
                    cursor = v.date_stop
            if cursor < gen_to:
                intervals.append((cursor, gen_to))

            for sub_from, sub_to in intervals:
                if sub_from < sub_to:
                    reset_vals = {}
                    if contract.date_generated_to and contract.date_generated_to > sub_from:
                        reset_vals["date_generated_to"] = sub_from
                    if contract.date_generated_from and contract.date_generated_from > sub_from:
                        reset_vals["date_generated_from"] = sub_from
                    if reset_vals:
                        contract.sudo().write(reset_vals)
                    contract.sudo()._generate_work_entries(sub_from, sub_to)
