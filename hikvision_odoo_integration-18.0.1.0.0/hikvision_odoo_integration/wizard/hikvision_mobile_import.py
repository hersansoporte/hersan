# -*- coding: utf-8 -*-
import base64
import csv
import io
import logging
import re
import unicodedata
from datetime import date, datetime, time, timedelta

import pytz

from odoo import _, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)

LOCAL_TZ = pytz.timezone('America/Mexico_City')

SLOT_FIELDS = (
    'check_in',
    'almuerzo_out',
    'almuerzo_in',
    'comida_out',
    'comida_in',
    'check_out',
)

SLOT_META = {
    'check_in': ('mobile_checkin', 'Entrada'),
    'almuerzo_out': ('mobile_almuerzo_out', 'Salida Almuerzo'),
    'almuerzo_in': ('mobile_almuerzo_in', 'Regreso Almuerzo'),
    'comida_out': ('mobile_comida_out', 'Salida Comida'),
    'comida_in': ('mobile_comida_in', 'Regreso Comida'),
    'check_out': ('mobile_checkout', 'Salida'),
}

HEADER_ALIASES = {
    'id': {
        'id', 'id de persona', 'id empleado', 'employee id',
        'person id', 'numero de empleado', 'emp id', 'employee no',
    },
    'date': {
        'fecha', 'date', 'fecha de transaccion',
        'transaction date', 'attendance date',
    },
    'time': {
        'tiempo', 'hora', 'time', 'hora de transaccion', 'punch time',
    },
    'location': {
        'ubicacion', 'location', 'direccion', 'address', 'area',
    },
    'remarks': {
        'observaciones', 'observacion', 'remarks', 'remark',
        'nota', 'notas', 'comment', 'comments',
    },
    'first_name': {
        'nombre', 'first name', 'nombre completo', 'full name',
    },
    'last_name': {
        'apellido', 'last name', 'apellidos',
    },
}


class HikvisionMobileImport(models.TransientModel):
    _name = 'hikvision.mobile.import'
    _description = 'Importar checadas móviles de Hik-Connect'

    file_data = fields.Binary(string='Archivo exportado (.xlsx / .xls / .csv)', required=True)
    file_name = fields.Char(string='Nombre del archivo')
    dry_run = fields.Boolean(
        string='Solo vista previa (sin guardar)',
        default=True,
        help='Simula la importación y muestra qué cambiaría sin modificar la base de datos.',
    )
    almuerzo_start = fields.Float(string='Inicio ventana Almuerzo', default=9.5)
    almuerzo_end = fields.Float(string='Fin ventana Almuerzo', default=12.5)
    comida_start = fields.Float(string='Inicio ventana Comida', default=12.5)
    comida_end = fields.Float(string='Fin ventana Comida', default=16.5)
    result_message = fields.Text(string='Resultado', readonly=True)

    def _normalize_text(self, value):
        text = str(value or '').strip().lower()
        text = unicodedata.normalize('NFKD', text)
        text = ''.join(ch for ch in text if not unicodedata.combining(ch))
        return re.sub(r'\s+', ' ', text)

    def _clean_emp_id(self, value):
        if value is None or isinstance(value, bool):
            return ''
        if isinstance(value, int):
            return str(value).strip()
        if isinstance(value, float):
            return str(int(value)) if value.is_integer() else str(value).strip()
        text = str(value).strip()
        if re.fullmatch(r'\d+\.0+', text):
            text = text.split('.', 1)[0]
        return text

    def _read_rows(self):
        if not self.file_data:
            raise UserError(_('Sube un archivo .xlsx, .xls o .csv antes de continuar.'))
        raw = base64.b64decode(self.file_data)
        fname = (self.file_name or '').lower()

        if fname.endswith(('.xlsx', '.xlsm')):
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
            try:
                ws = wb.active
                return [list(row) for row in ws.iter_rows(values_only=True)]
            finally:
                wb.close()

        if fname.endswith('.xls'):
            import xlrd
            book = xlrd.open_workbook(file_contents=raw)
            sheet = book.sheet_by_index(0)
            rows = []
            for r_idx in range(sheet.nrows):
                row_vals = []
                for c_idx in range(sheet.ncols):
                    cell = sheet.cell(r_idx, c_idx)
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        row_vals.append(xlrd.xldate_as_datetime(cell.value, book.datemode))
                    elif cell.ctype == xlrd.XL_CELL_TEXT:
                        row_vals.append(cell.value.strip())
                    else:
                        row_vals.append(cell.value)
                rows.append(row_vals)
            return rows

        decoded = None
        for enc in ('utf-8-sig', 'utf-8', 'latin-1'):
            try:
                decoded = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if decoded is None:
            raise UserError(_('No se pudo decodificar el archivo CSV.'))

        sample_lines = [ln for ln in decoded.splitlines() if ln.strip()][:5]
        sample = '\n'.join(sample_lines)
        counts = {',': sample.count(','), ';': sample.count(';'), '\t': sample.count('\t')}
        delimiter = max(counts, key=counts.get) if any(counts.values()) else ','
        return [row for row in csv.reader(io.StringIO(decoded), delimiter=delimiter)]

    def _find_header_and_map(self, rows):
        for idx, row in enumerate(rows[:25]):
            col_map = {}
            for c_idx, cell in enumerate(row):
                norm = self._normalize_text(cell)
                if not norm:
                    continue
                for key, aliases in HEADER_ALIASES.items():
                    if key not in col_map and norm in aliases:
                        col_map[key] = c_idx
            if 'id' in col_map and 'date' in col_map and 'time' in col_map:
                return idx, col_map

        preview = []
        for row in rows[:5]:
            if any(str(c or '').strip() for c in row):
                preview.append(str(row))
        raise UserError(_(
            'No se encontraron las columnas obligatorias (ID, Fecha, Tiempo).\n'
            'Primeras filas detectadas:\n%s'
        ) % '\n'.join(preview))

    def _parse_local_date(self, val):
        if isinstance(val, datetime):
            return val.date()
        if isinstance(val, date):
            return val
        text = str(val or '').strip()
        if not text:
            return None
        date_part = re.split(r'[ T]', text, maxsplit=1)[0]
        for fmt in ('%d/%m/%Y', '%d-%m-%Y', '%Y-%m-%d', '%Y/%m/%d', '%d/%m/%y'):
            try:
                return datetime.strptime(date_part, fmt).date()
            except ValueError:
                continue
        return None

    def _parse_local_time(self, val):
        if isinstance(val, datetime):
            return val.time().replace(microsecond=0)
        if isinstance(val, time):
            return val.replace(microsecond=0)
        if isinstance(val, timedelta):
            total_sec = int(round(val.total_seconds())) % 86400
            h, rem = divmod(total_sec, 3600)
            m, s = divmod(rem, 60)
            return time(h, m, s)
        if isinstance(val, (int, float)) and 0.0 <= float(val) < 1.0:
            total_sec = min(int(round(float(val) * 86400)), 86399)
            h, rem = divmod(total_sec, 3600)
            m, s = divmod(rem, 60)
            return time(h, m, s)
        t_str = self._normalize_text(val).replace('.', '').strip()
        if not t_str:
            return None
        t_str = re.sub(r'\b([ap])\s*m\b', r'\1m', t_str).upper()
        for fmt in ('%I:%M:%S %p', '%I:%M %p', '%I:%M:%S%p', '%I:%M%p', '%H:%M:%S', '%H:%M'):
            try:
                return datetime.strptime(t_str, fmt).time()
            except ValueError:
                continue
        return None

    def _local_hour_float(self, utc_naive):
        local_dt = pytz.UTC.localize(utc_naive).astimezone(LOCAL_TZ)
        return local_dt.hour + local_dt.minute / 60.0 + local_dt.second / 3600.0

    def _format_note(self, slot_label, location, remark):
        parts = [slot_label]
        loc = str(location or '').strip()
        rem = str(remark or '').strip()
        if loc and loc != '--':
            parts.append(loc)
        if rem and rem != '--':
            parts.append(rem)
        return 'Checó en celular (%s)' % ' - '.join(parts)

    def _append_note(self, existing_note, note_line):
        if not note_line:
            return existing_note or False
        lines = [ln for ln in (existing_note or '').splitlines() if ln.strip()]
        if note_line not in lines:
            lines.append(note_line)
        return '\n'.join(lines)

    def _get_mobile_attendance_type(self):
        logs_model = self.env['hikvision.logs']
        field_def = logs_model._fields.get('attendance_type')
        if not field_def or field_def.type != 'selection':
            return False
        sel_dict = dict(field_def._description_selection(self.env))
        if '16' in sel_dict:
            return '16'
        for key, label in sel_dict.items():
            if 'mobile' in str(label).lower() or 'app' in str(label).lower():
                return key
        return '255' if '255' in sel_dict else False

    def _find_employee(self, emp_no):
        Employee = self.env['hr.employee']
        emp = Employee.search([('hikvision_number', '=', emp_no)], limit=1)
        if emp:
            return emp, None
        archived = Employee.with_context(active_test=False).search([
            ('hikvision_number', '=', emp_no),
            ('active', '=', False),
        ], limit=1)
        if archived:
            return None, 'archivado (%s)' % archived.name
        return None, 'sin coincidencia en hikvision_number'

    def _load_day_state(self, employee, local_date):
        day_start = LOCAL_TZ.localize(datetime.combine(local_date, time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
        day_next = LOCAL_TZ.localize(datetime.combine(local_date + timedelta(days=1), time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
        att = self.env['hr.attendance'].search([
            ('employee_id', '=', employee.id),
            ('check_in', '>=', day_start),
            ('check_in', '<', day_next),
        ], order='check_in asc', limit=1)
        if not att:
            return {
                'exists': False,
                'att_rec': False,
                'has_approval': False,
                'auto_closed': False,
                'obs': '',
                'check_in': None,
                'almuerzo_out': None,
                'almuerzo_in': None,
                'comida_out': None,
                'comida_in': None,
                'check_out': None,
                'mobile_checkin': False,
            }
        obs = att.observaciones or ''
        return {
            'exists': True,
            'att_rec': att,
            'has_approval': bool(att.adjustment_approval_id),
            'auto_closed': 'cierre preventivo' in obs.lower(),
            'obs': obs,
            'check_in': att.check_in,
            'almuerzo_out': att.almuerzo_out,
            'almuerzo_in': att.almuerzo_in,
            'comida_out': att.comida_out,
            'comida_in': att.comida_in,
            'check_out': att.check_out,
            'mobile_checkin': bool(att.mobile_checkin),
        }

    def _prepare_later_open_attendances(self, employee, utc_dt):
        """Cierra asistencias abiertas sin check_out para permitir crear un registro histórico."""
        open_atts = self.env['hr.attendance'].search([
            ('employee_id', '=', employee.id),
            ('check_out', '=', False),
        ], order='check_in asc')
        closed_notes = []
        wrote_any = False
        for open_att in open_atts:
            # Si la asistencia abierta es posterior a utc_dt, cerrarla al menos 1 min después de su check_in
            close_dt = max(utc_dt, open_att.check_in + timedelta(minutes=1))
            local_open = pytz.UTC.localize(open_att.check_in).astimezone(LOCAL_TZ).strftime('%d/%m/%Y %H:%M')
            local_close = pytz.UTC.localize(close_dt).astimezone(LOCAL_TZ).strftime('%d/%m/%Y %H:%M')
            note = self._append_note(
                open_att.observaciones,
                'Cierre automático por importación móvil histórica (%s -> %s; revisar salida real)' % (local_open, local_close),
            )
            if not self.dry_run:
                open_att.sudo().write({
                    'check_out': close_dt,
                    'observaciones': note,
                })
                wrote_any = True
            closed_notes.append('cerró turno abierto %s' % local_open)
        if wrote_any:
            self.env['hr.attendance'].flush_model()
        return closed_notes

    def _apply_to_attendance(self, state, employee, utc_dt, location, remark):
        """Aplica una checada móvil al estado del día (real o simulado)."""
        if state['has_approval']:
            return 'skip_approval', 'Omitida: asistencia con ajuste aprobado previo'

        for field_name in SLOT_FIELDS:
            existing_dt = state[field_name]
            if existing_dt and abs((utc_dt - existing_dt).total_seconds()) <= 120:
                return 'skip_dup_att', 'Ya existe en asistencia (±2 min en %s)' % SLOT_META[field_name][1]

        Attendance = self.env['hr.attendance']

        # Caso 1: no existe asistencia ese día -> crear registro nuevo
        if not state['exists']:
            closed_info = self._prepare_later_open_attendances(employee, utc_dt)
            note = self._format_note('Entrada', location, remark)
            if closed_info:
                note = self._append_note(note, 'Nota: %s al importar fecha anterior' % '; '.join(closed_info))
            if not self.dry_run:
                try:
                    new_att = Attendance.sudo().create({
                        'employee_id': employee.id,
                        'check_in': utc_dt,
                        'mobile_checkin': True,
                        'observaciones': note,
                    })
                    state['att_rec'] = new_att
                except ValidationError as exc:
                    return 'conflict', 'Conflicto de validación al crear Entrada: %s' % str(exc)
            state['exists'] = True
            state['check_in'] = utc_dt
            state['mobile_checkin'] = True
            state['obs'] = note
            msg = 'Crear asistencia -> Entrada'
            if closed_info:
                msg += ' (%s)' % '; '.join(closed_info)
            return 'create', msg

        hour_float = self._local_hour_float(utc_dt)

        # Caso 2: checada anterior a la Entrada registrada
        if state['check_in'] and utc_dt < state['check_in']:
            prev_in = state['check_in']
            prev_hour = self._local_hour_float(prev_in)
            prev_mob = state['mobile_checkin']
            target_move = None
            if self.almuerzo_start <= prev_hour < self.almuerzo_end and not state['almuerzo_out']:
                target_move = 'almuerzo_out'
            elif self.comida_start <= prev_hour < self.comida_end and not state['comida_out']:
                target_move = 'comida_out'
            elif prev_hour >= self.comida_end and not state['check_out']:
                target_move = 'check_out'
            if not target_move:
                return 'conflict', 'Conflicto: checada anterior a Entrada sin hueco libre'

            move_mob_field, move_label = SLOT_META[target_move]
            note = self._append_note(state['obs'], self._format_note('Entrada', location, remark))
            if not self.dry_run:
                state['att_rec'].sudo().write({
                    target_move: prev_in,
                    move_mob_field: prev_mob,
                    'check_in': utc_dt,
                    'mobile_checkin': True,
                    'observaciones': note,
                })
            state[target_move] = prev_in
            state['check_in'] = utc_dt
            state['mobile_checkin'] = True
            state['obs'] = note
            return 'update', 'Actualizar -> Entrada (movió previa a %s)' % move_label

        # Caso 3: determinar columna destino por ventana horaria
        slot = None
        replacing_auto = False
        if hour_float < self.almuerzo_start:
            return 'conflict', 'Conflicto: checada matutina adicional posterior a Entrada'
        elif self.almuerzo_start <= hour_float < self.almuerzo_end:
            if not state['almuerzo_out']:
                slot = 'almuerzo_out'
            elif not state['almuerzo_in'] and utc_dt > state['almuerzo_out']:
                slot = 'almuerzo_in'
            else:
                return 'conflict', 'Conflicto: Almuerzo ya completo'
        elif self.comida_start <= hour_float < self.comida_end:
            if not state['comida_out']:
                slot = 'comida_out'
            elif not state['comida_in'] and utc_dt > state['comida_out']:
                slot = 'comida_in'
            else:
                return 'conflict', 'Conflicto: Comida ya completa'
        elif hour_float >= self.comida_end:
            if not state['check_out']:
                slot = 'check_out'
            elif state['auto_closed'] and utc_dt > state['check_in']:
                slot = 'check_out'
                replacing_auto = True
            else:
                return 'conflict', 'Conflicto: Salida ya registrada'

        mob_field, slot_label = SLOT_META[slot]
        note = self._append_note(state['obs'], self._format_note(slot_label, location, remark))
        if not self.dry_run:
            state['att_rec'].sudo().write({
                slot: utc_dt,
                mob_field: True,
                'observaciones': note,
            })
        state[slot] = utc_dt
        state['obs'] = note
        if replacing_auto:
            state['auto_closed'] = False
            return 'update', 'Actualizar -> Salida (reemplaza cierre preventivo)'
        return 'update', 'Actualizar -> %s' % slot_label

    def action_import(self):
        self.ensure_one()
        if not (self.almuerzo_start < self.almuerzo_end <= self.comida_start < self.comida_end):
            raise UserError(_('Verifica las ventanas horarias: Almuerzo debe terminar antes o igual al inicio de Comida.'))

        rows = self._read_rows()
        header_idx, col_map = self._find_header_and_map(rows)

        parsed = []
        invalid_rows = 0
        for row_num, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
            if not row or not any(str(c or '').strip() for c in row):
                continue

            def get_cell(key):
                return row[col_map[key]] if key in col_map and col_map[key] < len(row) else None

            emp_no = self._clean_emp_id(get_cell('id'))
            d_val = self._parse_local_date(get_cell('date'))
            t_val = self._parse_local_time(get_cell('time'))
            if not emp_no or not d_val or not t_val:
                invalid_rows += 1
                continue
            local_dt = datetime.combine(d_val, t_val)
            utc_dt = LOCAL_TZ.localize(local_dt).astimezone(pytz.UTC).replace(tzinfo=None)
            name_parts = [str(get_cell('first_name') or '').strip(), str(get_cell('last_name') or '').strip()]
            full_name = ' '.join(p for p in name_parts if p)
            parsed.append({
                'row_num': row_num,
                'emp_no': emp_no,
                'full_name': full_name,
                'local_date': d_val,
                'local_dt': local_dt,
                'utc_dt': utc_dt,
                'location': get_cell('location'),
                'remark': get_cell('remarks'),
            })

        parsed.sort(key=lambda item: (item['emp_no'], item['utc_dt']))

        Logs = self.env['hikvision.logs']
        mobile_att_type = self._get_mobile_attendance_type()
        emp_cache = {}
        day_states = {}

        stats = {
            'create': 0,
            'update': 0,
            'logs_created': 0,
            'skip_dup_att': 0,
            'skip_approval': 0,
            'conflict': 0,
            'unmatched': 0,
        }
        details = []

        for item in parsed:
            emp_no = item['emp_no']
            if emp_no not in emp_cache:
                emp_cache[emp_no] = self._find_employee(emp_no)
            employee, reason = emp_cache[emp_no]
            ts_label = item['local_dt'].strftime('%d/%m/%Y %H:%M:%S')

            if not employee:
                stats['unmatched'] += 1
                details.append('[%s] ID %s (%s) -> %s' % (ts_label, emp_no, item['full_name'] or '?', reason))
                continue

            dup_log = Logs.search([
                ('employee_id', '=', employee.id),
                ('punch_type', '=', '6'),
                ('punching_time', '>=', item['utc_dt'] - timedelta(seconds=5)),
                ('punching_time', '<=', item['utc_dt'] + timedelta(seconds=5)),
            ], limit=1)
            if not dup_log:
                stats['logs_created'] += 1
                if not self.dry_run:
                    log_vals = {
                        'employee_id': employee.id,
                        'punch_type': '6',
                        'date': item['local_date'],
                        'punching_time': item['utc_dt'],
                    }
                    if mobile_att_type:
                        log_vals['attendance_type'] = mobile_att_type
                    Logs.sudo().create(log_vals)

            state_key = (employee.id, item['local_date'])
            if state_key not in day_states:
                day_states[state_key] = self._load_day_state(employee, item['local_date'])

            outcome, message = self._apply_to_attendance(
                day_states[state_key],
                employee,
                item['utc_dt'],
                item['location'],
                item['remark'],
            )
            stats[outcome] += 1
            details.append('[%s] %s (%s) -> %s' % (ts_label, employee.name, emp_no, message))

        mode_label = 'VISTA PREVIA (NO SE GUARDARON CAMBIOS)' if self.dry_run else 'IMPORTACIÓN APLICADA'
        header_lines = [
            '=== %s ===' % mode_label,
            'Filas válidas leídas: %d (filas inválidas/vacías ignoradas: %d)' % (len(parsed), invalid_rows),
            'Asistencias nuevas: %d | Actualizadas: %d | Logs móviles nuevos: %d' % (
                stats['create'], stats['update'], stats['logs_created'],
            ),
            'Omitidas por duplicado en asistencia: %d | Por ajuste aprobado: %d | Conflictos: %d | IDs sin empatar: %d' % (
                stats['skip_dup_att'], stats['skip_approval'], stats['conflict'], stats['unmatched'],
            ),
            '',
            '--- Detalle ---',
        ]
        max_lines = 80
        body = details[:max_lines]
        if len(details) > max_lines:
            body.append('... y %d filas más.' % (len(details) - max_lines))

        self.result_message = '\n'.join(header_lines + body)
        _logger.info(
            'Hikvision mobile import (%s): %s',
            'dry_run' if self.dry_run else 'applied',
            stats,
        )
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }
