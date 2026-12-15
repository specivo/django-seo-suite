
import django
import django.core.validators
import seo_suite.site_scope
from django.db import migrations, models

# Django 5.1 renamed CheckConstraint(check=...) to condition=; 6.0 removed check=.
_CHECK = "condition" if django.VERSION >= (5, 1) else "check"


class Migration(migrations.Migration):

    initial = True

    dependencies = [
    ]

    operations = [
        migrations.CreateModel(
            name='Redirect',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('site_scope', seo_suite.site_scope.SiteScopeField(default=0, editable=False, verbose_name='site')),
                ('source', models.CharField(help_text='Path such as /old-page/ (no query string), or a regular expression for regex rules.', max_length=2000, verbose_name='source')),
                ('match_type', models.CharField(choices=[('exact', 'Exact path'), ('regex', 'Regular expression')], default='exact', max_length=8, verbose_name='match type')),
                ('match_key', models.CharField(editable=False, max_length=64)),
                ('site_id', models.PositiveIntegerField(blank=True, help_text='Leave blank to apply to all sites.', null=True, validators=[django.core.validators.MinValueValidator(1)], verbose_name='site id')),
                ('language', models.CharField(blank=True, help_text='Leave blank to apply to all languages.', max_length=10, verbose_name='language')),
                ('target', models.CharField(blank=True, help_text='A path such as /new-page/ or a full http(s) URL. Leave blank for 410 and 451.', max_length=2000, verbose_name='target')),
                ('target_key', models.CharField(blank=True, editable=False, max_length=64)),
                ('status', models.PositiveSmallIntegerField(choices=[(301, '301 Moved Permanently'), (302, '302 Found'), (307, '307 Temporary Redirect'), (308, '308 Permanent Redirect'), (410, '410 Gone'), (451, '451 Unavailable For Legal Reasons')], default=301, verbose_name='status')),
                ('keep_query', models.BooleanField(default=True, help_text="Append the visitor's query string to the target.", verbose_name='keep query string')),
                ('enabled', models.BooleanField(default=True, verbose_name='enabled')),
                ('auto_created', models.BooleanField(default=False, editable=False, verbose_name='created automatically')),
                ('source_object', models.CharField(blank=True, editable=False, max_length=255, verbose_name='source object')),
                ('note', models.CharField(blank=True, max_length=255, verbose_name='note')),
                ('hits', models.PositiveBigIntegerField(default=0, editable=False, verbose_name='hits')),
                ('last_hit_at', models.DateTimeField(blank=True, editable=False, null=True, verbose_name='last hit')),
                ('created_at', models.DateTimeField(auto_now_add=True, verbose_name='created')),
                ('updated_at', models.DateTimeField(auto_now=True, verbose_name='updated')),
            ],
            options={
                'verbose_name': 'redirect',
                'verbose_name_plural': 'redirects',
                'permissions': [('change_regex_redirect', 'Can add and change regex redirects')],
                'indexes': [models.Index(fields=['match_type', 'enabled'], name='redirect_type_enabled'), models.Index(fields=['target_key'], name='redirect_target_key')],
                'constraints': [models.UniqueConstraint(fields=('match_key', 'site_scope'), name='redirect_unique_key_scope'), models.CheckConstraint(**{_CHECK: models.Q(models.Q(('site_id__isnull', True), ('site_scope', 0)), models.Q(('site_id__gte', 1), ('site_id__isnull', False), ('site_scope', models.F('site_id'))), _connector='OR')}, name='redirect_scope_matches_site', violation_error_message='Site 0 is not a valid site: leave the site blank to apply to all sites.'), models.CheckConstraint(**{_CHECK: models.Q(('match_type__in', ['exact', 'regex']))}, name='redirect_match_type'), models.CheckConstraint(**{_CHECK: models.Q(('status__in', [301, 302, 307, 308, 410, 451]))}, name='redirect_status')],
            },
        ),
    ]
