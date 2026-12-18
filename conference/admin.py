from django import forms
from django.conf import settings
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import models
from django.http import HttpResponse
from django.template import Template, RequestContext
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html
from django.contrib.admin import widgets
from urllib.parse import urlencode
from wsgiref.util import FileWrapper

from conference.models import Attendee, Abstract, Session, SessionAbstract, AttendeeEmail
from conference.forms import AbstractAdminForm
from conference.admin_filters import *
from conference.utils import email_attendee

from logistics.models import Acceptance, MARC, HousingPreferences, HousingAssignments, Dinner, Activities, Swag, Buses, Bus
from logistics.admin_filters import AttendeeQuARCFilter, AcceptedFilter, DroppedFilter

import csv
from datetime import datetime
import os
import tempfile, zipfile

# The admin panel for creating and managing conference objects
class QuARCAdmin(admin.ModelAdmin):
    list_filter = [QuARCFilter]

def add_attendee_acceptance(modeladmin, request, queryset, accepted):
    Acceptance.objects.filter(attendee__in=queryset.all()).update(latest=False)
    for attendee in queryset.all():
        Acceptance.objects.create(attendee=attendee, latest=True, edit_time=datetime.now(),
                                  accepted=accepted)
@admin.action(description="Accept attendees")
def accept_attendees(modeladmin, request, queryset):
    add_attendee_acceptance(modeladmin, request, queryset, True)
@admin.action(description="Reject attendees")
def reject_attendees(modeladmin, request, queryset):
    add_attendee_acceptance(modeladmin, request, queryset, False)
@admin.action(description="Remove session assignment")
def remove_attendee_session_assignment(modeladmin, request, queryset):
    SessionAbstract.objects.filter(abstract__pk__in=queryset.values('authored_abstract__pk')).delete()
@admin.action(description="Delete attendees logistics")
def delete_attendee_logistics(modeladmin, request, queryset):
    MARC.objects.filter(attendee__pk__in=queryset.values('pk')).update(latest=False)
    HousingPreferences.objects.filter(attendee__pk__in=queryset.values('pk')).update(latest=False)
    Dinner.objects.filter(attendee__pk__in=queryset.values('pk')).update(latest=False)
    Activities.objects.filter(attendee__pk__in=queryset.values('pk')).update(latest=False)
    Swag.objects.filter(attendee__pk__in=queryset.values('pk')).update(latest=False)
    Bus.objects.filter(attendee__pk__in=queryset.values('pk')).update(latest=False)
@admin.action(description='Export attendees to CSV')
def export_attendees_to_csv(modeladmin, request, queryset):
    '''Export attendees and all their logistics to CSV. Abstract attachments not included.'''
    RM_FIELDS = ['ID', 'id', 'attendee', 'latest', 'edit_time', 'edit_reason']
    models = [Abstract, Acceptance, MARC, HousingPreferences, HousingAssignments,
              Dinner, Activities, Swag, Bus]
    filename = 'attendees'
    response = HttpResponse(content_type='text/csv',
                            headers={"Content-Disposition": f'attachment; filename="{filename}.csv"'})
    writer = csv.writer(response)

    fields = {'attendee': [Attendee._meta.get_field('first_name'),
                           Attendee._meta.get_field('last_name'),
                           Attendee._meta.get_field('email'),
                           Attendee._meta.get_field('status'),
                           Attendee._meta.get_field('affiliation')]}
    header_row = [field.verbose_name for field in fields['attendee']]
    for model in models:
        opts = model._meta
        model_fields = [field for field in opts.get_fields()
                        if not field.many_to_many and not field.one_to_many]
        model_fields = [field for field in model_fields if field.name not in RM_FIELDS]

        fields[opts.verbose_name] = model_fields
        header_row += [field.verbose_name for field in model_fields]
    # Write header information
    writer.writerow(header_row)
    # Write data rows
    for obj in queryset:
        data_row = []
        for field in fields['attendee']:
            value = getattr(obj, field.name)
            if isinstance(value, datetime):
                value = value.strftime('%Y-%m-%d')
            if isinstance(value, int):
                value = getattr(obj, 'get_{}_display'.format(field.name))()
            data_row.append(value)
        for model in models:
            if model in [Abstract]: # Models without a latest
                model_attendee_data = model.objects.filter(attendee=obj).first()
            else:
                model_attendee_data = model.objects.filter(attendee=obj, latest=True).first()
            for field in fields[model._meta.verbose_name]:
                if model_attendee_data is None:
                    data_row.append('')
                    continue

                value = getattr(model_attendee_data, field.name)
                if isinstance(value, datetime):
                    value = value.strftime('%Y-%m-%d')
                data_row.append(value)
        writer.writerow(data_row)

    return response
@admin.action(description='Email attendees')
def email_attendees(modeladmin, request, queryset):
    if 'post' in request.POST:
        # Second call to this form, so we can now send.
        subject = request.POST['subject']

        email_template = Template(request.POST['message'])

        for attendee in queryset:
            context = RequestContext(request, {'attendee': attendee})
            message = email_template.render(context)

            email_attendee(attendee, subject, message)

        return None

    context = {
        **modeladmin.admin_site.each_context(request), 'title': f'Email attendees',
        'action_checkbox_name': admin.helpers.ACTION_CHECKBOX_NAME,
        'queryset': queryset, 'module_name': modeladmin.opts.verbose_name_plural,
        'opts': modeladmin.opts
    }

    return TemplateResponse(request, 'admin/email_attendees.html', context)

class AttendeeAcceptedFilter(AcceptedFilter):
    filter_param = 'pk__in'
class AttendeeDroppedFilter(DroppedFilter):
    filter_param = 'pk__in'

class AttendeeLogisticsFilter(admin.SimpleListFilter):
    title = 'Logistics'
    parameter_name = 'Logistics'

    def lookups(self, request, model_admin):
        return [('complete', 'Complete'), ('partial', 'Partial'), ('none', 'None')]

    def queryset(self, request, queryset):
        if self.value() == 'complete':
            ids = []
            ids.append(HousingPreferences.objects.filter(latest=True).values('attendee_id'))
            ids.append(Dinner.objects.filter(latest=True).values('attendee_id'))
            ids.append(Activities.objects.filter(latest=True).values('attendee_id'))
            ids.append(Swag.objects.filter(latest=True).values('attendee_id'))
            ids.append(Bus.objects.filter(latest=True).values('attendee_id'))
            return queryset.filter(**{'pk__in': id_list for id_list in ids})
        elif self.value() == 'partial':
            ids = []
            ids += HousingPreferences.objects.filter(latest=True).values_list('attendee_id', flat=True)
            ids += Dinner.objects.filter(latest=True).values_list('attendee_id', flat=True)
            ids += Activities.objects.filter(latest=True).values_list('attendee_id', flat=True)
            ids += Swag.objects.filter(latest=True).values_list('attendee_id', flat=True)
            ids += Bus.objects.filter(latest=True).values_list('attendee_id', flat=True)
            ids = list(set(ids))
            return queryset.filter(pk__in=ids)
        elif self.value() == 'none':
            ids = []
            ids += HousingPreferences.objects.filter(latest=True).values_list('attendee_id', flat=True)
            ids += Dinner.objects.filter(latest=True).values_list('attendee_id', flat=True)
            ids += Activities.objects.filter(latest=True).values_list('attendee_id', flat=True)
            ids += Swag.objects.filter(latest=True).values_list('attendee_id', flat=True)
            ids += Bus.objects.filter(latest=True).values_list('attendee_id', flat=True)
            ids = list(set(ids))
            return queryset.exclude(pk__in=ids)
        else:
            return queryset

@admin.display(description='Abstract Session')
def abstract_session(abstract):
    ses_abs = SessionAbstract.objects.filter(abstract=abstract).first()
    if ses_abs is not None:
        return '{}, Poster #{}'.format(ses_abs.session.name, ses_abs.number)

class AttendeeAbstractInline(admin.StackedInline):
    extra = 0
    max_num = 0 # Don't create an abstract
    show_change_link = True
    exclude = ('author_list', 'funding_sources', 'publications', 'figure', 'figure_caption',
               'seeking_internships', 'seeking_positions', 'elevator_pitch', 'oral_presentation',
               'cqe_feature', 'resume', 'graduation_date')
    readonly_fields = ('title', 'abstract', 'research_group', abstract_session)
    model = Abstract

class AttendeeLogisticsInline(admin.TabularInline):
    extra = 0
    max_num = 1 # Edit existing, unless it doesn't exist
    show_change_link = True
    exclude = ('latest',)
    readonly_fields = ('edit_time',)

    def get_queryset(self, request):
        '''We want to list only the latest logistics for each attendee.'''
        return super().get_queryset(request).filter(latest=True)

class AttendeeAcceptanceInline(AttendeeLogisticsInline):
    model = Acceptance
class AttendeeLogisticsMARCInline(AttendeeLogisticsInline):
    model = MARC
class AttendeeLogisticsHousingPreferencesInline(AttendeeLogisticsInline):
    model = HousingPreferences
    fk_name = 'attendee'
class AttendeeLogisticsHousingAssignmentsInline(AttendeeLogisticsInline):
    model = HousingAssignments
    fk_name = 'attendee'
class AttendeeLogisticsDinnerInline(AttendeeLogisticsInline):
    model = Dinner
class AttendeeLogisticsActivitiesInline(AttendeeLogisticsInline):
    model = Activities
class AttendeeLogisticsSwagInline(AttendeeLogisticsInline):
    model = Swag
class AttendeeLogisticsBusInline(AttendeeLogisticsInline):
    model = Bus
class AttendeeLogisticsBusLeaderInline(admin.TabularInline):
    model = Buses
    fk_name = 'leader'
    extra = 0
    max_num = 1
    show_change_link = False
    exclude = ('quarc', 'capacity')
    readonly_fields = ('type', 'number', 'leader_phone_number')
    verbose_name = 'Bus Leader'
    verbose_name_plural = 'Bus Leader'

    def has_add_permission(self, request, obj=None):
        return False
class AttendeeEmailInline(admin.TabularInline):
    def admin_link(self, instance):
        '''Need special admin link because AttendeeEmail is in structure, not conference.'''
        url = reverse('admin:structure_attendeeemailproxy_change', args=(instance.id,))
        return format_html(f'<a href="{url}">View</a>')

    model = AttendeeEmail
    extra = 0
    show_change_link = False
    exclude = ('html_message', 'text_message')
    readonly_fields = ('admin_link', 'timestamp', 'subject')

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

@admin.display(description='Research Group')
def abstract_research_group(attendee):
    if attendee.authored_abstract:
        return attendee.authored_abstract.research_group
    else:
        return ''

@admin.display(description='Abstract Title')
def abstract_title(attendee):
    if attendee.authored_abstract:
        return attendee.authored_abstract.title
    else:
        return attendee.abstract_title

@admin.display(description='Abstract Session')
def attendee_abstract_session(attendee):
    if attendee.authored_abstract:
        return abstract_session(attendee.authored_abstract)
    else:
        return ''

@admin.display(description='Abstract Content')
def abstract_content(attendee):
    if attendee.authored_abstract:
        return attendee.authored_abstract.abstract
    else:
        return ''

def logistics_complete(attendee, model):
    return len(model.objects.filter(latest=True, attendee=attendee)) > 0
@admin.display(description='Housing Logistics', boolean=True)
def housing_logistics_complete(attendee):
    return logistics_complete(attendee, HousingPreferences)
@admin.display(description='Dinner Logistics', boolean=True)
def dinner_logistics_complete(attendee):
    return logistics_complete(attendee, Dinner)
@admin.display(description='Activities Logistics', boolean=True)
def activities_logistics_complete(attendee):
    return logistics_complete(attendee, Activities)
@admin.display(description='Swag Logistics', boolean=True)
def swag_logistics_complete(attendee):
    return logistics_complete(attendee, Swag)
@admin.display(description='Bus Logistics', boolean=True)
def bus_logistics_complete(attendee):
    return logistics_complete(attendee, Bus)
@admin.display(description='MARC Logistics', boolean=True)
def marc_logistics_complete(attendee):
    return logistics_complete(attendee, MARC)

@admin.display(description='Housing Assigned', boolean=True)
def housing_assigned(attendee):
    return logistics_complete(attendee, HousingAssignments)
@admin.display(description='Bus To Assigned', boolean=True)
def bus_to_assigned(attendee):
    return len(Bus.objects.filter(latest=True, bus_to_assignment__isnull=False,
                                  attendee=attendee)) > 0
@admin.display(description='Bus From Assigned', boolean=True)
def bus_from_assigned(attendee):
    return len(Bus.objects.filter(latest=True, bus_from_assignment__isnull=False,
                                  attendee=attendee)) > 0

class AbstractAddWidgetWrapper(widgets.RelatedFieldWidgetWrapper):
    '''Special foreign key widget wrapper for passing attendee id to abstract form.'''

    def __init__(self, *args, **kwargs):
        self.attendee = kwargs.pop('attendee', None)
        super().__init__(*args, **kwargs)

    def __deepcopy__(self, memo):
        obj = super().__deepcopy__(memo)
        obj.attendee = self.attendee
        return obj

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        if self.attendee is not None:
            context['url_params'] += '&' + urlencode({'attendee': self.attendee.pk})
        return context

class AttendeeAdmin(admin.ModelAdmin):
    list_filter = [QuARCFilter, AttendeeAcceptedFilter, AttendeeDroppedFilter, 'status',
                   AttendeeLogisticsFilter, AttendeeAbstractSessionFilter]
    list_display = ['first_name', 'last_name', 'email', 'status', 'affiliation',
                    abstract_research_group, abstract_title, attendee_abstract_session, abstract_content]
    list_display_links = ['first_name', 'last_name']
    fields = ['quarc', ('first_name', 'middle_name', 'last_name', 'suffix'),
              'email', ('status', 'affiliation'), 'authored_abstract', 'abstract_title',
              (housing_logistics_complete, dinner_logistics_complete,
               activities_logistics_complete, swag_logistics_complete,
               bus_logistics_complete, marc_logistics_complete),
              (housing_assigned, bus_to_assigned, bus_from_assigned)]
    readonly_fields = (housing_logistics_complete, dinner_logistics_complete,
                       activities_logistics_complete, swag_logistics_complete,
                       bus_logistics_complete, marc_logistics_complete,
                       housing_assigned, bus_to_assigned, bus_from_assigned)
    actions = [accept_attendees, reject_attendees, remove_attendee_session_assignment,
               delete_attendee_logistics, email_attendees, export_attendees_to_csv]
    inlines = (AttendeeAbstractInline,
               AttendeeAcceptanceInline,
               AttendeeLogisticsDinnerInline,
               AttendeeLogisticsHousingPreferencesInline,
               AttendeeLogisticsHousingAssignmentsInline,
               AttendeeLogisticsSwagInline,
               AttendeeLogisticsBusInline,
               AttendeeLogisticsBusLeaderInline,
               AttendeeLogisticsActivitiesInline,
               AttendeeLogisticsMARCInline,
               AttendeeEmailInline)
    change_form_template = 'admin/attendee_change_form.html'

    def get_actions(self, request):
        def assign_session_gen(session):
            def assign_session(self, request, queryset):
                idx = 0
                for attendee in queryset:
                    abstract = attendee.authored_abstract
                    if abstract is None:
                        continue
                    while idx < 1000:
                        idx += 1
                        assignment = SessionAbstract(session=session, abstract=abstract, number=idx)
                        try:
                            assignment.full_clean()
                            assignment.save()
                            break
                        except ValidationError:
                            continue
            return assign_session

        actions = super().get_actions(request)

        sessions = Session.objects.all()

        conf = None
        if request.GET is None or 'quarc' not in request.GET:
            try:
                conf = QuARCConference.objects.latest('year')
            except ObjectDoesNotExist:
                pass
        elif 'quarc' in request.GET:
            try:
                conf = get_conference(request.GET['quarc'])
            except ValueError:
                pass
        if conf is not None:
            sessions = sessions.filter(quarc=conf)

        for session in sessions:
            name = 'add_to_{}'.format(session.pk)
            actions[name] = (assign_session_gen(session), name, 'Add to {}'.format(session))

        return actions

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        # Add attendee id to abstract add form url parameters via special widget
        field = form.base_fields.get('authored_abstract')
        if field is not None and obj is not None and obj.pk is not None:
            wrapper = field.widget
            field.widget = AbstractAddWidgetWrapper(wrapper.widget, wrapper.rel,
                                                    wrapper.admin_site, attendee=obj,
                                                    can_add_related=wrapper.can_add_related,
                                                    can_change_related=wrapper.can_change_related,
                                                    can_delete_related=wrapper.can_delete_related,
                                                    can_view_related=wrapper.can_view_related)
        return form
admin.site.register(Attendee, AttendeeAdmin)

@admin.action(description='Download abstracts')
def download_abstracts(modeladmin, request, queryset):
    RM_FIELDS = ['ID', 'attendee', 'figure', 'resume']
    opts = modeladmin.model._meta
    filename = opts.verbose_name
    csv_tempfile = tempfile.TemporaryFile('w+')
    writer = csv.writer(csv_tempfile)

    attendee_fields = [Attendee._meta.get_field('first_name'),
                       Attendee._meta.get_field('last_name'),
                       Attendee._meta.get_field('email')]
    fields = [field for field in opts.get_fields() if not field.many_to_many and not field.one_to_many]
    fields = [field for field in fields if field.name not in RM_FIELDS]
    # Prepare the zipfile of figures and resumes
    response = HttpResponse(content_type='application/zip',
                            headers={'Content-Disposition': 'attachment; filename=abstract_data.zip'})
    archive = zipfile.ZipFile(response, 'w', zipfile.ZIP_DEFLATED)
    # Write a first row with header information
    columns = [field.verbose_name for field in attendee_fields + fields] + ['figure', 'resume']
    writer.writerow(columns)
    # Write data rows
    for obj in queryset:
        data_row = []
        for field in attendee_fields:
            value = getattr(obj.attendee, field.name)
            if isinstance(value, datetime):
                value = value.strftime('%Y-%m-%d')
            data_row.append(value)
        for field in fields:
            value = getattr(obj, field.name)
            if isinstance(value, datetime):
                value = value.strftime('%Y-%m-%d')
            data_row.append(value)

        if len(obj.figure.name) > 0:
            path = obj.figure.name
            archive_filename = 'abstract_data/figures/{}{}'.format(obj.attendee.email, os.path.splitext(path)[1])
            archive.write(os.path.join(settings.MEDIA_ROOT, path), archive_filename)
            data_row.append(archive_filename)
        else:
            data_row.append('')

        if len(obj.resume.name) > 0:
            path = obj.resume.name
            archive_filename = 'abstract_data/resumes/{}{}'.format(obj.attendee.email, os.path.splitext(path)[1])
            archive.write(os.path.join(settings.MEDIA_ROOT, path), archive_filename)
            data_row.append(archive_filename)
        else:
            data_row.append('')

        writer.writerow(data_row)

    csv_tempfile.seek(0)
    archive.writestr('abstract_data/abstract_data.csv', csv_tempfile.read())
    archive.close()
    return response
@admin.action(description="Remove session assignment")
def remove_abstract_session_assignment(modeladmin, request, queryset):
    SessionAbstract.objects.filter(abstract__pk__in=queryset.values('pk')).delete()

class AbstractAdmin(admin.ModelAdmin):
    list_filter = [AttendeeQuARCFilter, AcceptedFilter, DroppedFilter, AbstractSessionFilter]
    actions = [download_abstracts, remove_abstract_session_assignment]
    form = AbstractAdminForm
    list_display = ('attendee', 'title', 'research_area', 'research_group', abstract_session, 'abstract')

    def get_actions(self, request):
        def assign_session_gen(session):
            def assign_session(self, request, queryset):
                idx = 0
                for abstract in queryset:
                    while idx < 1000:
                        idx += 1
                        assignment = SessionAbstract(session=session, abstract=abstract, number=idx)
                        try:
                            assignment.full_clean()
                            assignment.save()
                            break
                        except ValidationError:
                            continue
            return assign_session

        actions = super().get_actions(request)

        sessions = Session.objects.all()

        conf = None
        if request.GET is None or 'quarc' not in request.GET:
            try:
                conf = QuARCConference.objects.latest('year')
            except ObjectDoesNotExist:
                pass
        elif 'quarc' in request.GET:
            try:
                conf = get_conference(request.GET['quarc'])
            except ValueError:
                pass
        if conf is not None:
            sessions = sessions.filter(quarc=conf)

        for session in sessions:
            name = 'add_to_{}'.format(session.pk)
            actions[name] = (assign_session_gen(session), name, 'Add to {}'.format(session))

        return actions

    def get_changeform_initial_data(self, request):
        # Preselect the attendee of the abstract when available from request.
        initial = super().get_changeform_initial_data(request)
        if 'attendee' in initial:
            attendee = Attendee.objects.filter(pk=initial['attendee']).first()
            if attendee is not None:
                initial['attendee'] = attendee.pk
        return initial

    def response_add(self, request, obj, post_url_continue=None):
        # Associate abstract with attendee.
        if 'attendee' in request.POST:
            attendee = Attendee.objects.filter(pk=request.POST['attendee']).first()
            if attendee is not None:
                attendee.authored_abstract = obj
                attendee.save()
        return super().response_add(request, obj, post_url_continue)
admin.site.register(Abstract, AbstractAdmin)

class SessionAbstractInlineForm(forms.ModelForm):
    '''Form to allow filtering abstracts by QuARC year.'''
    abstract_field = forms.ModelChoiceField(queryset=Abstract.objects.none())

    class Meta:
        model = SessionAbstract
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not hasattr(self.instance, 'session'):
            return
        quarc = getattr(self.instance.session, 'quarc', None)
        qs = Abstract.objects.order_by('attendee', 'title')
        if quarc is not None:
            qs = qs.filter(attendee__quarc=quarc)
        self.fields['abstract_field'].queryset = qs
        current_abstract = Abstract.objects.filter(pk=self.instance.abstract.pk).first()
        self.fields['abstract_field'].initial = current_abstract

class SessionAbstractInline(admin.TabularInline):
    model = SessionAbstract
    extra = 0
    show_change_link = True

    fields = ('abstract_field', 'number')

    form = SessionAbstractInlineForm

class SessionAdmin(QuARCAdmin):
    list_display = ('name', 'quarc')

    inlines = [SessionAbstractInline]

admin.site.register(Session, SessionAdmin)

@admin.action(description='Export assignments to CSV')
def export_session_abstract_to_csv(modeladmin, request, queryset):
    '''Export abstract session assignments to CSV.'''
    filename = 'session_abstract_assignments'
    response = HttpResponse(content_type='text/csv',
                            headers={"Content-Disposition": f'attachment; filename="{filename}.csv"'})
    writer = csv.writer(response)

    fields = ['attendee_first_name', 'attendee_last_name',
              'title', 'research_area', 'session', 'number']
    header_row = [field for field in fields]
    # Write header information
    writer.writerow(header_row)
    # Write data rows
    for obj in queryset:
        data_row = [obj.abstract.attendee.first_name,
                    obj.abstract.attendee.last_name,
                    obj.abstract.title,
                    obj.abstract.research_area,
                    obj.session,
                    obj.number,
                    ]
        writer.writerow(data_row)

    return response
@admin.action(description='Email session assignments')
def email_session_assignments(modeladmin, request, queryset):
    if 'post' in request.POST:
        # Second call to this form, so we can now send the email.
        subject = request.POST['subject']

        email_template = Template(request.POST['message'])

        for session_abstract in queryset:
            context = RequestContext(request, {'attendee': session_abstract.abstract.attendee,
                                               'session': session_abstract.session,
                                               'number': session_abstract.number})
            message = email_template.render(context)

            email_attendee(session_abstract.abstract.attendee, subject, message)

        return None

    context = {
        **modeladmin.admin_site.each_context(request), 'title': f'Email session assignments',
        'action_checkbox_name': admin.helpers.ACTION_CHECKBOX_NAME,
        'queryset': queryset, 'module_name': modeladmin.opts.verbose_name_plural,
        'opts': modeladmin.opts
    }

    return TemplateResponse(request, 'admin/email_attendees_session.html', context)

class SessionAbstractAdmin(admin.ModelAdmin):
    list_filter = [SessionQuARCFilter, 'session', 'abstract__research_area']
    list_display = ('abstract__attendee', 'abstract__title', 'session', 'number',
                    'abstract__research_area')
    actions = [export_session_abstract_to_csv, email_session_assignments]

admin.site.register(SessionAbstract, SessionAbstractAdmin)
