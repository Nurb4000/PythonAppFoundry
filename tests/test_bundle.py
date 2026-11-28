"""Tests for module bundle import/export."""
import pytest


class TestModuleExport:
    """Test XML export of modules."""

    def test_export_module_xml(self, app_context, sample_module):
        """Export should produce valid XML with module data."""
        from app.services.bundle import export_module
        xml_str = export_module(sample_module)
        assert '<?xml' in xml_str
        assert '<module' in xml_str
        assert 'test-module' in xml_str
        assert 'Test Module' in xml_str

    def test_export_includes_scripts(self, app_context, sample_script):
        """Export should include scripts belonging to the module."""
        from app.services.bundle import export_module
        xml_str = export_module(sample_script.module)
        assert 'test_script' in xml_str
        assert 'hello world' in xml_str


class TestModuleImport:
    """Test XML import of modules."""

    def test_import_minimal_module(self, app_context, clean_db):
        """Import a minimal valid module XML."""
        from app.services.bundle import import_module
        from app.models import Module

        xml_str = '''<?xml version="1.0" encoding="UTF-8"?>
<module name="Imported" slug="imported-test" version="1.0.0" author="Test">
</module>'''

        m = import_module(xml_str)
        assert m.name == 'Imported'
        assert m.slug == 'imported-test'
        assert m.version == '1.0.0'

    def test_import_with_script(self, app_context, clean_db):
        """Import a module containing a script."""
        from app.services.bundle import import_module
        from app.models import Module, Script

        xml_str = '''<?xml version="1.0" encoding="UTF-8"?>
<module name="WithScript" slug="with-script" version="1.0.0" author="Test">
  <scripts>
    <script name="hello" language="python">
      _result = "hello from import"
    </script>
  </scripts>
</module>'''

        m = import_module(xml_str)
        scripts = Script.query.filter_by(module_id=m.id).all()
        assert len(scripts) == 1
        assert scripts[0].name == 'hello'

    def test_import_duplicate_slug_raises(self, app_context, sample_module):
        """Import with duplicate slug should raise ValueError."""
        from app.services.bundle import import_module

        xml_str = '''<?xml version="1.0" encoding="UTF-8"?>
<module name="Duplicate" slug="test-module" version="1.0.0" author="Test">
</module>'''

        with pytest.raises(ValueError, match='already exists'):
            import_module(xml_str)

    def test_import_update_existing(self, app_context, sample_module):
        """Import with update_existing=True should update the module name and bump patch version."""
        from app.services.bundle import import_module

        xml_str = '''<?xml version="1.0" encoding="UTF-8"?>
<module name="Updated Module" slug="test-module" version="2.0.0" author="Updater">
</module>'''

        m = import_module(xml_str, update_existing=True)
        assert m.name == 'Updated Module'
        # Bundle import auto-bumps patch version on update
        assert m.version.startswith('1.0.')  # Patch bump from 1.0.0


class TestBundleFidelity:
    """F3: v2 bundles preserve access controls and module state exactly."""

    @staticmethod
    def _rich_module(clean_db):
        from app import db
        from app.models import (Form, Group, Module, Route, ScheduledTask,
                                Script, Trigger)

        group = Group(name='phase2-fidelity-group')
        module = Module(
            name='Fidelity module', slug='phase2-fidelity', version='1.2.3',
            author='Test', description='desc', enabled=False, is_system=False,
            bpmn_xml='<definitions/>', bpmn_description='BPMN source',
            requirements_text='requests',
        )
        db.session.add(group)
        db.session.add(module)
        db.session.flush()
        script = Script(module_id=module.id, name='fidelity_script',
                        language='python', description='script description',
                        source_code='_result = 1')
        form = Form(module_id=module.id, name='fidelity_form', schema_json='[]')
        db.session.add_all([script, form])
        db.session.flush()
        route = Route(module_id=module.id, slug='/fidelity', methods='GET',
                      title='Fidelity', auth_required=True,
                      allowed_groups=str(group.id), script_id=script.id,
                      form_id=form.id)
        task = ScheduledTask(module_id=module.id, name='fidelity_task',
                             cron_expression='0 1 * * *', enabled=False,
                             script_id=script.id)
        trigger = Trigger(module_id=module.id, name='fidelity_trigger',
                          event_type='webhook', target_table='', enabled=False,
                          auth_token='secret-token', hmac_secret='secret-hmac',
                          script_id=script.id)
        db.session.add_all([route, task, trigger])
        db.session.commit()
        return module, group

    def test_export_is_schema_v2_and_omits_secrets(self, app_context, clean_db):
        from app.services.bundle import export_module

        module, group = self._rich_module(clean_db)
        xml = export_module(module)

        assert 'schema_version="2"' in xml
        assert 'enabled="false"' in xml
        assert 'is_system="false"' in xml
        assert '<bpmn_xml>' in xml and '&lt;definitions/&gt;' in xml
        assert group.name in xml
        assert 'fidelity_script' in xml
        assert 'script description' in xml
        assert 'enabled="false"' in xml
        assert 'secret-token' not in xml
        assert 'secret-hmac' not in xml

    def test_import_restores_v2_fields_and_preserves_trigger_secrets(
            self, app_context, clean_db):
        from app import db
        from app.models import Module
        from app.services.bundle import export_module, import_module

        module, group = self._rich_module(clean_db)
        xml = export_module(module)
        module_id = module.id

        restored = import_module(xml, update_existing=True, module_id=module_id,
                                 preserve_version=True)
        db.session.expire_all()
        restored = db.session.get(Module, module_id)

        assert restored.version == '1.2.3'
        assert restored.enabled is False
        assert restored.is_system is False
        assert restored.bpmn_xml == '<definitions/>'
        assert restored.bpmn_description == 'BPMN source'
        route = restored.routes.first()
        assert route.allowed_groups == str(group.id)
        assert route.auth_required is True
        assert restored.scripts.first().description == 'script description'
        assert restored.scheduled_tasks.first().enabled is False
        trigger = restored.triggers.first()
        assert trigger.enabled is False
        assert trigger.auth_token == 'secret-token'
        assert trigger.hmac_secret == 'secret-hmac'

    def test_export_import_export_round_trip_is_identical(self, app_context,
                                                          clean_db):
        from app import db
        from app.models import Module
        from app.services.bundle import export_module, import_module

        module, _group = self._rich_module(clean_db)
        first = export_module(module)
        module_id = module.id

        import_module(first, update_existing=True, module_id=module_id,
                      preserve_version=True)
        db.session.expire_all()
        second = export_module(db.session.get(Module, module_id))

        assert second == first

    def test_v1_bundle_still_imports_numeric_group_ids(self, app_context,
                                                       clean_db):
        from app import db
        from app.models import Group
        from app.services.bundle import import_module

        group = Group(name='legacy-group')
        db.session.add(group)
        db.session.commit()

        xml = f'''<module name="Legacy" slug="legacy-bundle" version="1.0.0">
  <routes>
    <route slug="/legacy" method="GET" auth_required="true"
           allowed_groups="{group.id}" />
  </routes>
</module>'''
        module = import_module(xml)
        db.session.expire_all()
        assert module.routes.first().allowed_groups == str(group.id)
        assert module.enabled is True

    def test_unknown_schema_version_is_rejected(self, app_context, clean_db):
        from app.services.bundle import import_module

        xml = '''<module name="Future" slug="future-bundle" version="1.0.0"
                        schema_version="99" />'''
        with pytest.raises(ValueError, match='Unsupported bundle schema version'):
            import_module(xml)

    def test_missing_group_fails_closed(self, app_context, clean_db):
        from app import db
        from app.models import Module
        from app.services.bundle import import_module

        xml = '''<module name="Missing group" slug="missing-group-bundle"
                        version="1.0.0" schema_version="2">
  <routes>
    <route slug="/restricted" method="GET" auth_required="true">
      <allowed_groups><group name="NoSuchGroup" /></allowed_groups>
    </route>
  </routes>
</module>'''
        module = import_module(xml)
        db.session.expire_all()
        allowed = db.session.get(Module, module.id).routes.first().allowed_groups
        assert allowed == 'name:NoSuchGroup'
        assert not any(token.isdigit() for token in allowed.split(','))


class TestXXESafety:
    """Test XML parsing safety against XXE attacks."""

    def test_xxe_entity_expansion(self, app_context):
        """XXE entity expansion should be blocked by defusedxml."""
        from app.services.xml_utils import safe_fromstring, XMLParseError

        # Basic external entity attempt — defusedxml blocks entities
        xxe_xml = '''<?xml version="1.0"?>
<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<module name="XXE" slug="xxe-test" version="1.0.0" author="Test">&xxe;</module>'''

        with pytest.raises(XMLParseError):
            safe_fromstring(xxe_xml)

    def test_billion_laughs_guard(self, app_context):
        """Billion laughs attack should be blocked by defusedxml."""
        from app.services.xml_utils import safe_fromstring, XMLParseError

        # Simplified billion laughs — entities are blocked
        bl_xml = '''<?xml version="1.0"?>
<!DOCTYPE r [
  <!ENTITY a "ha">
  <!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">
  <!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;">
]>
<module name="BL" slug="bl-test" version="1.0.0" author="Test">&c;</module>'''

        with pytest.raises(XMLParseError):
            safe_fromstring(bl_xml)
