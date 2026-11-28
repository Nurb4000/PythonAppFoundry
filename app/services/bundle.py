import logging
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from slugify import slugify

from app import db
from app.models import (Module, Route, Script, Form, ScheduledTask, Trigger,
                        QueryReport, Template, Credential, Group)

# Setting keys a bundle is never permitted to seed on a fresh instance. Matching
# is case-insensitive and covers secrets plus access-control / platform flags.
_SENSITIVE_SETTING_PATTERNS = (
    'password', 'secret', 'token', 'api_key', 'apikey', 'llm_api_key',
    'smtp_password', 'imap_password', 'private_key',
    'registration_disabled', 'registration_require_approval',
    'csrf_enabled', 'session_', 'admin_', 'debug',
)

# v2 adds module flags/BPMN data, route group restrictions, task/trigger
# enabled flags, and script descriptions. Older bundles without the
# ``schema_version`` attribute are still accepted as v1.
BUNDLE_SCHEMA_VERSION = 2


def _bundle_bool(elem, name, default=False):
    raw = elem.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


def _bundle_schema_version(root):
    """Return the bundle schema version, rejecting unsupported future formats."""
    raw = root.get('schema_version', '1')
    try:
        version = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f'Unsupported bundle schema version "{raw}"')
    if version < 1 or version > BUNDLE_SCHEMA_VERSION:
        raise ValueError(
            f'Unsupported bundle schema version {version}; '
            f'maximum supported is {BUNDLE_SCHEMA_VERSION}'
        )
    return version


def _group_name_by_id():
    return {g.id: g.name for g in Group.query.all()}


def _import_allowed_groups(route_elem):
    """Resolve exported group names back to local IDs, failing closed."""
    name_to_id = {g.name: g.id for g in Group.query.all()}
    known_ids = set(name_to_id.values())
    tokens = []
    groups_elem = route_elem.find('allowed_groups')
    if groups_elem is not None:
        for group_elem in groups_elem.findall('group'):
            name = (group_elem.get('name') or '').strip()
            gid = (group_elem.get('id') or '').strip()
            if name:
                mapped = name_to_id.get(name)
                # An unresolved name is stored as a non-numeric sentinel that
                # can never match a user's numeric group ID (S6/F3).
                tokens.append(str(mapped) if mapped is not None else f'name:{name}')
            elif gid.isdigit():
                tokens.append(gid if int(gid) in known_ids else f'id:{gid}')
    else:
        # Legacy attribute form: numeric IDs, kept verbatim.
        for token in (route_elem.get('allowed_groups') or '').split(','):
            token = token.strip()
            if token:
                tokens.append(token)
    return ','.join(tokens)


def _is_sensitive_setting_key(key):
    """Return True if a setting key is sensitive and must not be bundle-imported."""
    if not key:
        return False
    low = key.lower()
    return any(pattern in low for pattern in _SENSITIVE_SETTING_PATTERNS)


def export_module(module):
    root = ET.Element('module')
    root.set('schema_version', str(BUNDLE_SCHEMA_VERSION))
    root.set('name', module.name)
    root.set('slug', module.slug)
    root.set('version', module.version)
    root.set('author', module.author)
    root.set('enabled', str(bool(module.enabled)).lower())
    root.set('is_system', str(bool(module.is_system)).lower())

    desc = ET.SubElement(root, 'description')
    desc.text = module.description

    for tag in ('bpmn_xml', 'bpmn_description'):
        elem = ET.SubElement(root, tag)
        elem.text = getattr(module, tag) or ''

    # Group IDs are local to a database, so export names where they resolve.
    # Orphaned IDs are kept as id:<n> so an import cannot silently open a
    # previously restricted route; unresolved names become name:<name>.
    group_names = _group_name_by_id()

    routes_elem = ET.SubElement(root, 'routes')
    for route in module.routes:
        r = ET.SubElement(routes_elem, 'route')
        r.set('slug', route.slug)
        r.set('method', route.methods)
        r.set('title', route.title)
        r.set('auth_required', str(route.auth_required).lower())
        if route.script:
            r.set('script', route.script.name)
        if route.form:
            r.set('form', route.form.name)
        allowed_elem = ET.SubElement(r, 'allowed_groups')
        for raw_id in (route.allowed_groups or '').split(','):
            token = raw_id.strip()
            if not token:
                continue
            group_elem = ET.SubElement(allowed_elem, 'group')
            if token.isdigit():
                name = group_names.get(int(token))
                if name is not None:
                    group_elem.set('name', name)
                else:
                    group_elem.set('id', token)
            else:
                group_elem.set('name', token)

    scripts_elem = ET.SubElement(root, 'scripts')
    for script in module.scripts:
        s = ET.SubElement(scripts_elem, 'script')
        s.set('name', script.name)
        s.set('language', script.language)
        s.set('description', script.description or '')
        s.text = f'\n{script.source_code}\n'

    forms_elem = ET.SubElement(root, 'forms')
    for form in module.forms:
        f = ET.SubElement(forms_elem, 'form')
        f.set('name', form.name)
        f.text = f'\n{form.schema_json}\n'

    templates_elem = ET.SubElement(root, 'templates')
    for tpl in module.templates:
        t = ET.SubElement(templates_elem, 'template')
        t.set('name', tpl.name)
        t.set('content_type', tpl.content_type)
        t.set('description', tpl.description or '')
        body = ET.SubElement(t, 'body')
        body.text = f'\n{tpl.body}\n'

    tasks_elem = ET.SubElement(root, 'scheduled_tasks')
    for task in module.scheduled_tasks:
        t = ET.SubElement(tasks_elem, 'task')
        t.set('name', task.name)
        t.set('script', task.script.name if task.script else '')
        t.set('schedule', task.cron_expression)
        t.set('enabled', str(bool(task.enabled)).lower())

    triggers_elem = ET.SubElement(root, 'triggers')
    for trigger in module.triggers:
        tg = ET.SubElement(triggers_elem, 'trigger')
        tg.set('name', trigger.name)
        tg.set('event', trigger.event_type)
        tg.set('table', trigger.target_table)
        tg.set('script', trigger.script.name if trigger.script else '')
        tg.set('enabled', str(bool(trigger.enabled)).lower())
        # auth_token/hmac_secret are deliberately never exported (S7).

    queries_elem = ET.SubElement(root, 'query_reports')
    for q in module.query_reports:
        elem = ET.SubElement(queries_elem, 'query_report')
        elem.set('name', q.name or '')
        elem.set('chart_type', q.chart_type or 'none')
        elem.set('label_column', q.label_column or '')
        elem.set('data_columns', q.data_columns or '')
        elem.set('chart_title', q.chart_title or '')
        elem.set('schedule_cron', q.schedule_cron or '')
        elem.set('email_to', q.email_to or '')
        elem.set('email_subject', q.email_subject or '')
        desc = ET.SubElement(elem, 'description')
        desc.text = q.description or ''
        sql_elem = ET.SubElement(elem, 'sql')
        sql_elem.text = q.sql or ''

    # Credentials (name, type, description only — never values)
    creds = module.credentials.all()
    if creds:
        creds_elem = ET.SubElement(root, 'credentials')
        for c in creds:
            ce = ET.SubElement(creds_elem, 'credential')
            ce.set('name', c.name)
            ce.set('type', c.credential_type)
            ce.set('description', c.description or '')

    # Requirements (pip dependencies)
    if module.requirements_text:
        req_elem = ET.SubElement(root, 'requirements')
        req_elem.text = f'\n{module.requirements_text}\n'

    return ET.tostring(root, encoding='unicode', xml_declaration=True)


def import_module(xml_str, update_existing=False, module_id=None,
                  preserve_version=False):
    from app.services.xml_utils import safe_fromstring
    root = safe_fromstring(xml_str)

    if root.tag != 'module':
        raise ValueError('Root element must be <module>')

    _bundle_schema_version(root)  # Reject unknown/future bundle formats.

    name = root.get('name', 'Untitled')
    new_slug = root.get('slug', slugify(name))
    version = root.get('version', '1.0.0')
    author = root.get('author', '')

    # Determine existing module to update
    trigger_secrets = {}
    existing = None
    if module_id:
        existing = db.session.get(Module, module_id)
        if not existing:
            raise ValueError(f'Module with id {module_id} not found')
    else:
        existing = db.session.query(Module).filter_by(slug=new_slug).first()

    if existing:
        if update_existing:
            # Secrets are never in the bundle; carry them over by trigger name
            # so a restore does not silently disable webhook authentication.
            trigger_secrets = {
                t.name: (t.auth_token, t.hmac_secret)
                for t in existing.triggers.all()
            }
            # Explicitly delete related objects to ensure cascade works
            for route in existing.routes.all():
                db.session.delete(route)
            for script in existing.scripts.all():
                db.session.delete(script)
            for form in existing.forms.all():
                db.session.delete(form)
            for task in existing.scheduled_tasks.all():
                db.session.delete(task)
            for trigger in existing.triggers.all():
                db.session.delete(trigger)
            for query in existing.query_reports.all():
                db.session.delete(query)
            for tpl in existing.templates.all():
                db.session.delete(tpl)
            db.session.flush()
            # Update in place to preserve the module ID
            module = existing
            module.name = name
            module.slug = new_slug
            module.description = root.findtext('description') or ''
            if preserve_version:
                module.version = version
            else:
                # Auto-bump patch version when updating
                try:
                    parts = module.version.split('.')
                    major, minor, patch = int(parts[0]), int(parts[1]), int(parts[2])
                    module.version = f'{major}.{minor}.{patch + 1}'
                except (IndexError, ValueError):
                    module.version = version
            module.author = author
            module.enabled = _bundle_bool(root, 'enabled', True)
            # Only an existing system module can stay a system module. A
            # bundle must not be able to mint undeletable modules on import.
            module.is_system = bool(existing.is_system)
            module.bpmn_xml = root.findtext('bpmn_xml') or ''
            module.bpmn_description = root.findtext('bpmn_description') or ''
            module.requirements_text = (root.find('requirements').text.strip()
                                        if root.find('requirements') is not None
                                        and root.find('requirements').text else '')
            db.session.flush()
        else:
            raise ValueError(f'Module with slug "{new_slug}" already exists')
    else:
        module = Module(
            name=name,
            slug=new_slug,
            description=(root.findtext('description') or ''),
            version=version,
            author=author,
            enabled=_bundle_bool(root, 'enabled', True),
            # A fresh import never mints a protected system module.
            is_system=False,
            bpmn_xml=root.findtext('bpmn_xml') or '',
            bpmn_description=root.findtext('bpmn_description') or '',
            requirements_text=(root.find('requirements').text.strip()
                               if root.find('requirements') is not None
                               and root.find('requirements').text else ''),
        )
        db.session.add(module)
        db.session.flush()

    # Scripts first (routes/tasks/triggers reference them)
    scripts_elem = root.find('scripts')
    script_map = {}
    if scripts_elem is not None:
        for s_elem in scripts_elem.findall('script'):
            script = Script(
                module_id=module.id,
                name=s_elem.get('name', 'unnamed'),
                language=s_elem.get('language', 'python'),
                description=s_elem.get('description', ''),
                source_code=(s_elem.text or '').strip(),
            )
            db.session.add(script)
            db.session.flush()
            script_map[script.name] = script

    # Forms
    forms_elem = root.find('forms')
    form_map = {}
    if forms_elem is not None:
        for f_elem in forms_elem.findall('form'):
            form = Form(
                module_id=module.id,
                name=f_elem.get('name', 'unnamed'),
                schema_json=(f_elem.text or '').strip() or '[]',
            )
            db.session.add(form)
            db.session.flush()
            form_map[form.name] = form

    # Templates
    templates_elem = root.find('templates')
    template_map = {}
    if templates_elem is not None:
        for t_elem in templates_elem.findall('template'):
            tpl = Template(
                module_id=module.id,
                name=t_elem.get('name', 'unnamed'),
                body=(t_elem.findtext('body') or '').strip(),
                content_type=t_elem.get('content_type', 'html'),
                description=t_elem.get('description', ''),
            )
            db.session.add(tpl)
            db.session.flush()
            template_map[tpl.name] = tpl

    # Routes
    routes_elem = root.find('routes')
    if routes_elem is not None:
        # Check for conflicting route slugs with existing modules
        for r_elem in routes_elem.findall('route'):
            route_slug = r_elem.get('slug', '/')
            existing_route = db.session.query(Route).filter_by(slug=route_slug).first()
            if existing_route and existing_route.module_id != module.id:
                if update_existing:
                    db.session.delete(existing_route)
                    db.session.flush()
                else:
                    raise ValueError(
                        f'Route slug "{route_slug}" is already in use by '
                        f'module "{existing_route.module.name}". '
                        'Delete that route or use update_existing.'
                    )

        for r_elem in routes_elem.findall('route'):
            route = Route(
                module_id=module.id,
                slug=r_elem.get('slug', '/'),
                methods=r_elem.get('method', 'GET'),
                title=r_elem.get('title', ''),
                auth_required=r_elem.get('auth_required', 'false').lower() == 'true',
                allowed_groups=_import_allowed_groups(r_elem),
                script_id=script_map[r_elem.get('script', '')].id
                         if r_elem.get('script') in script_map else None,
                form_id=form_map[r_elem.get('form', '')].id
                        if r_elem.get('form') in form_map else None,
            )
            db.session.add(route)

    # Scheduled tasks
    tasks_elem = root.find('scheduled_tasks')
    if tasks_elem is not None:
        for t_elem in tasks_elem.findall('task'):
            task = ScheduledTask(
                module_id=module.id,
                name=t_elem.get('name', 'unnamed'),
                cron_expression=t_elem.get('schedule', '0 0 * * *'),
                enabled=_bundle_bool(t_elem, 'enabled', True),
                script_id=script_map[t_elem.get('script', '')].id
                         if t_elem.get('script') in script_map else None,
            )
            db.session.add(task)

    # Triggers
    triggers_elem = root.find('triggers')
    if triggers_elem is not None:
        for tg_elem in triggers_elem.findall('trigger'):
            auth_token, hmac_secret = trigger_secrets.get(
                tg_elem.get('name', 'unnamed'), ('', '')
            )
            trigger = Trigger(
                module_id=module.id,
                name=tg_elem.get('name', 'unnamed'),
                event_type=tg_elem.get('event', 'on_insert'),
                target_table=tg_elem.get('table', ''),
                enabled=_bundle_bool(tg_elem, 'enabled', True),
                auth_token=auth_token,
                hmac_secret=hmac_secret,
                script_id=script_map[tg_elem.get('script', '')].id
                         if tg_elem.get('script') in script_map else None,
            )
            db.session.add(trigger)

    # Query reports (scoped to this module)
    queries_elem = root.find('query_reports')
    if queries_elem is not None:
        _import_queries_from_element(queries_elem, module_id=module.id)

    # Credentials (create placeholders — never overwrite existing values)
    creds_created = []
    creds_elem = root.find('credentials')
    if creds_elem is not None:
        existing_cred_names = {c.name for c in module.credentials.all()}
        for ce in creds_elem.findall('credential'):
            cred_name = ce.get('name', '').strip()
            if not cred_name or cred_name in existing_cred_names:
                continue
            from app.services.credential_store import encrypt_value
            cred = Credential(
                module_id=module.id,
                name=cred_name,
                credential_type=ce.get('type', 'api_key'),
                description=ce.get('description', ''),
                value_encrypted=encrypt_value(''),
            )
            db.session.add(cred)
            creds_created.append(cred_name)

    # Module settings (set defaults only — never overwrite existing)
    settings_applied = []
    settings_elem = root.find('settings')
    if settings_elem is not None:
        from app.models import Setting
        for se in settings_elem.findall('setting'):
            key = se.get('key', '').strip()
            value = se.get('value', '')
            if not key:
                continue
            # Never let a bundle seed sensitive platform settings (secrets or
            # access-control flags) on a fresh instance. A malicious import could
            # otherwise pre-populate passwords or disable registration approval.
            if _is_sensitive_setting_key(key):
                logging.getLogger(__name__).warning(
                    'Skipping sensitive setting "%s" from bundle import', key
                )
                continue
            existingSetting = db.session.query(Setting).filter_by(key=key).first()
            if not existingSetting:
                db.session.add(Setting(key=key, value=value))
                settings_applied.append(key)

    db.session.commit()

    # Auto-detect dependencies for the imported module
    try:
        from app.services.dependencies import detect_dependencies
        detect_dependencies(module.id)
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f'Failed to detect dependencies for module {module.id}: {e}')

    # Requirements are recorded but NOT auto-installed.
    # Installing packages during import runs arbitrary code from untrusted XML,
    # so we surface them for explicit admin approval instead (see requirements_text).

    # Attach import metadata for callers to display in flash messages
    module._import_creds_created = creds_created
    module._import_settings_applied = settings_applied

    return module


def export_queries_xml(queries=None):
    """Export query reports as XML. Returns XML string.
    Accepts a list of QueryReport objects, a single QueryReport, or None (all).
    """
    if queries is None:
        queries = QueryReport.query.order_by(QueryReport.name).all()
    elif isinstance(queries, QueryReport):
        queries = [queries]

    root = ET.Element('query_reports')

    for q in queries:
        elem = ET.SubElement(root, 'query_report')
        elem.set('name', q.name or '')
        elem.set('chart_type', q.chart_type or 'none')
        elem.set('label_column', q.label_column or '')
        elem.set('data_columns', q.data_columns or '')
        elem.set('chart_title', q.chart_title or '')
        elem.set('schedule_cron', q.schedule_cron or '')
        elem.set('email_to', q.email_to or '')
        elem.set('email_subject', q.email_subject or '')

        desc = ET.SubElement(elem, 'description')
        desc.text = q.description or ''

        sql_elem = ET.SubElement(elem, 'sql')
        sql_elem.text = q.sql or ''

    return ET.tostring(root, encoding='unicode', xml_declaration=True)


def _import_queries_from_element(root, module_id=None, existing_names=None):
    """Import query reports from an <query_reports> Element. Skips duplicates.
    Returns list of (name, status) tuples. Does NOT commit.
    """
    if existing_names is None:
        existing_names = {q.name for q in QueryReport.query.all()}

    results = []
    for elem in root.findall('query_report'):
        name = elem.get('name', '').strip()
        if not name:
            results.append(('(unnamed)', 'skipped: no name'))
            continue
        if name in existing_names:
            results.append((name, 'skipped: already exists'))
            continue

        q = QueryReport(
            module_id=module_id,
            name=name,
            description=(elem.findtext('description') or '').strip(),
            sql=(elem.findtext('sql') or '').strip(),
            chart_type=elem.get('chart_type', 'none'),
            label_column=elem.get('label_column', ''),
            data_columns=elem.get('data_columns', ''),
            chart_title=elem.get('chart_title', ''),
            schedule_cron=elem.get('schedule_cron', ''),
            email_to=elem.get('email_to', ''),
            email_subject=elem.get('email_subject', ''),
        )
        db.session.add(q)
        existing_names.add(name)
        results.append((name, 'created'))

    return results
