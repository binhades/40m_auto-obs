#!/usr/bin/env python3
from nicegui import ui, app
import json
import re
from datetime import datetime
from pathlib import Path
import sys
import uuid

# Import shared logic
current_dir = Path(__file__).parent.resolve()
if str(current_dir) not in sys.path: sys.path.append(str(current_dir))
import obs_utils

VERSION = "v0.2.11 (Upload Size Cap)"

@ui.page('/')
def main_page():
    
    state = {
        'data': None, 
        'filename': None,
        'is_valid': False
    }

    upload_area = None
    preview_container = None
    status_card = None
    status_icon = None
    status_label = None
    preview_table = None
    save_btn = None

    def reset_view_only():
        if status_label: status_label.set_text("")
        if status_card: status_card.classes(remove='bg-green-100 bg-orange-100 bg-red-100 bg-blue-100')
        if status_icon: 
            status_icon.name = ''
            status_icon.classes(remove='text-green-500 text-orange-600 text-red-600 text-blue-600')

    def delete_task(row_uuid):
        if not state['data']: return
        state['data']["schedule"] = [t for t in state['data']["schedule"] if t.get('_ui_id') != row_uuid]
        validate_and_update_ui(state['data'], state['filename'])

    def validate_and_update_ui(data, filename):
        if preview_table is None: return

        # --- BUG FIX: Strip UI fields before strict schema validation ---
        for task in data.get("schedule", []):
            for k in ['ant_display', 'backend_display', 'dgain_display', '_ui_id', '_status', '_msg', '_class']:
                task.pop(k, None)
        # ----------------------------------------------------------------

        # 1. Run Verification
        is_valid, validation_result = obs_utils.verify_schedule(data)
        state['is_valid'] = is_valid
        state['data'] = data
        state['filename'] = filename

        # 2. Pre-process Rows
        rows = []
        
        for idx, task in enumerate(data.get("schedule", [])):
            if '_ui_id' not in task: task['_ui_id'] = str(uuid.uuid4())

            task['ant_display'] = ", ".join(task.get('antennas', []))
            modes = []
            if task.get('baseband_enabled'): modes.append("Baseband")
            if task.get('spec_enabled'):
                modes.append(f"Spec({task.get('spec_integ', '?')}, {task.get('spec_mode', '?')})")
            if task.get('psr_enabled'):
                modes.append(f"PSR({task.get('psr_integ', '?')}, {task.get('psr_mode', '?')})")
            task['backend_display'] = " + ".join(modes) if modes else "-"

            dg = task.get('dgain')
            if dg is None:
                task['dgain_display'] = "-"
            else:
                try:
                    d = int(dg, 16) if str(dg).lower().startswith("0x") else int(dg)
                    task['dgain_display'] = f"0x{d:04X}"
                except (TypeError, ValueError):
                    task['dgain_display'] = str(dg)

            # --- MULTI-ROW STATUS LOGIC ---
            if is_valid:
                task['_status'] = "OK"
                task['_msg'] = "Valid"
                task['_class'] = "bg-green-50 text-green-900"
            else:
                if isinstance(validation_result, dict) and idx in validation_result:
                    task['_status'] = "ERROR"
                    task['_msg'] = " | ".join(validation_result[idx])
                    task['_class'] = "bg-red-100 text-red-900 font-bold"
                else:
                    task['_status'] = "PENDING"
                    task['_msg'] = "-"
                    task['_class'] = "text-gray-500"
            
            rows.append(task)

        # 3. Update UI Elements
        if upload_area: upload_area.visible = False
        if preview_container: preview_container.visible = True
        
        preview_table.rows = rows

        reset_view_only()
        if is_valid:
            status_card.classes('bg-green-100')
            status_icon.name = 'check_circle'
            status_icon.classes('text-green-500')
            status_label.set_text("Validation Passed: Ready to Submit")
            save_btn.enable()
        else:
            status_card.classes('bg-red-100')
            status_icon.name = 'error'
            status_icon.classes('text-red-600')
            
            if isinstance(validation_result, dict) and 'global' in validation_result:
                global_msg = " | ".join(validation_result['global'])
                status_label.set_text(f"VALIDATION FAILED: {global_msg}")
            else:
                err_count = len(validation_result) if isinstance(validation_result, dict) else 1
                status_label.set_text(f"VALIDATION FAILED: Found errors in {err_count} task(s). Please review below.")
                
            save_btn.disable()

    async def handle_upload(e):
        try:
            content_str = ""
            filename = getattr(e, 'name', 'unknown.json')

            if hasattr(e, 'content'):
                content_bytes = await e.content.read()
                content_str = content_bytes.decode('utf-8')
            elif hasattr(e, 'file'):
                f = e.file
                if hasattr(f, 'read'):
                    content_bytes = f.read()
                    if hasattr(content_bytes, '__await__'):
                         content_bytes = await content_bytes
                    content_str = content_bytes.decode('utf-8')
                else:
                    content_str = str(f)

            if not content_str: raise ValueError("File is empty")
            
            data = json.loads(content_str)
            validate_and_update_ui(data, filename)
                
        except json.JSONDecodeError:
            ui.notify("Invalid JSON Syntax", type='negative')
        except Exception as err:
            ui.notify(f"Upload Error: {str(err)}", type='negative')

    def save_to_server():
        if not state['data'] or not state['is_valid']: return
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            unique_suffix = str(uuid.uuid4())[:6]
            new_filename = f"schedule_{timestamp}_{unique_suffix}.json"
            save_path = obs_utils.SCHEDULE_DIR / new_filename
            
            data_to_save = {"version": state['data'].get("version", "v1"), "schedule": []}
            for task in state['data']["schedule"]:
                clean = task.copy()
                for k in ['ant_display', 'backend_display', 'dgain_display', '_ui_id', '_status', '_msg', '_class']:
                    if k in clean: del clean[k]
                data_to_save["schedule"].append(clean)

            with open(save_path, 'w') as f: json.dump(data_to_save, f, indent=4)
            
            ui.notify(f"Saved: {new_filename}", type='positive')
            if status_card:
                status_card.classes('bg-blue-100', remove='bg-green-100')
                status_icon.name = 'cloud_done'
                status_icon.classes('text-blue-600', remove='text-green-500')
                status_label.set_text(f"SUBMITTED: {new_filename}")
            if save_btn: save_btn.disable()

        except Exception as e: ui.notify(f"Save Failed: {str(e)}", type='negative')

    def full_reset():
        state['data'] = None
        if preview_table: preview_table.rows = []
        if upload_area: upload_area.visible = True
        if preview_container: preview_container.visible = False

    # --- LAYOUT ---
    with ui.card().classes('w-full max-w-7xl mx-auto p-6 mt-10'):
        
        with ui.row().classes('w-full items-center gap-3 mb-6'):
            ui.icon('cloud_upload', size='lg').classes('text-blue-600')
            ui.label("FAST Core Array Schedule Uploader").classes('text-3xl text-black')
            ui.label(VERSION).classes('text-sm text-gray-400 font-mono bg-gray-100 px-2 py-1 rounded')
        
        ui.separator().classes('mb-6')

        # 1. Upload Area
        with ui.column().classes('w-full items-center py-10 border-2 border-dashed border-gray-300 rounded-lg bg-gray-50') as upload_area:
            ui.icon('upload_file', size='4rem').classes('text-gray-400 mb-2')
            ui.label("Drag & Drop JSON Schedule").classes('text-lg text-gray-500 font-medium')
            # Schedule files are KBs; a hard cap stops a 25 MB nginx-body
            # upload from being buffered per client for nothing.
            ui.upload(on_upload=handle_upload, auto_upload=True, multiple=False,
                      max_file_size=1_000_000).props('accept=.json flat color=primary')

        # 2. Preview Container
        with ui.column().classes('w-full gap-4') as preview_container:
            preview_container.visible = False
            
            with ui.row().classes('w-full p-4 rounded-lg items-center gap-4 border') as status_card:
                status_icon = ui.icon('', size='md')
                status_label = ui.label("").classes('font-bold text-lg')

            # Table Definition
            columns = [
                {'name': 'status', 'label': 'Status / Error', 'field': '_msg', 'align': 'left', 'classes': 'font-bold'},
                {'name': 'source', 'label': 'Source', 'field': 'source', 'align': 'left'},
                {'name': 'start_time_cst', 'label': 'Start (CST)', 'field': 'start_time_cst', 'align': 'left'},
                {'name': 'duration', 'label': 'Len', 'field': 'duration', 'align': 'left'},
                {'name': 'mode', 'label': 'Mode', 'field': 'mode', 'align': 'left'},
                {'name': 'backends', 'label': 'Backends', 'field': 'backend_display', 'align': 'left'},
                {'name': 'rfgain', 'label': 'RF Gain', 'field': 'rfgain', 'align': 'left'},
                {'name': 'dgain_display', 'label': 'DGain', 'field': 'dgain_display', 'align': 'left'},
                {'name': 'antennas', 'label': 'Antennas', 'field': 'ant_display', 'align': 'left'},
                {'name': 'action', 'label': 'Action', 'field': 'action', 'align': 'center'},
            ]
            
            preview_table = ui.table(columns=columns, rows=[], row_key='_ui_id').classes('w-full')
            
            preview_table.add_slot('body', r'''
                <q-tr :props="props" :class="props.row._class">
                    <q-td key="status" :props="props">
                        <q-icon v-if="props.row._status == 'ERROR'" name="warning" color="negative" size="sm" class="mr-2" />
                        <q-icon v-if="props.row._status == 'OK'" name="check" color="positive" size="sm" class="mr-2" />
                        {{ props.row._msg }}
                    </q-td>
                    <q-td key="source" :props="props">{{ props.row.source }}</q-td>
                    <q-td key="start_time_cst" :props="props">{{ props.row.start_time_cst }}</q-td>
                    <q-td key="duration" :props="props">{{ props.row.duration }}</q-td>
                    <q-td key="mode" :props="props">{{ props.row.mode }}</q-td>
                    <q-td key="backends" :props="props">{{ props.row.backend_display }}</q-td>
                    <q-td key="rfgain" :props="props">{{ props.row.rfgain }}</q-td>
                    <q-td key="dgain_display" :props="props">{{ props.row.dgain_display }}</q-td>
                    <q-td key="antennas" :props="props">{{ props.row.ant_display }}</q-td>
                    <q-td key="action" :props="props">
                        <q-btn icon="delete" color="negative" flat dense round @click="$parent.$emit('delete', props.row._ui_id)" />
                    </q-td>
                </q-tr>
            ''')
            preview_table.on('delete', lambda e: delete_task(e.args))

            with ui.row().classes('w-full justify-end gap-4 mt-4'):
                ui.button('Upload New File', on_click=full_reset, icon='upload').props('outline color=grey')
                save_btn = ui.button('SUBMIT TO SERVER', on_click=save_to_server, icon='save').classes('bg-blue-600 text-white')
                save_btn.disable()

if __name__ in {"__main__", "__mp_main__"}:
    # Loopback-only bind: the network entry point is the nginx reverse proxy
    # (https://atlas/uploader/ -> 127.0.0.1:8081).
    ui.run(title='FAST Uploader', host='127.0.0.1', port=8081, reload=False)
