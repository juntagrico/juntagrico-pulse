import copy
import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Avg, Count, F, FloatField, Prefetch, Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import pluralize
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods, require_POST
from juntagrico.config import Config

from juntagrico.entity.subs import SubscriptionPart
from juntagrico.models import Member, Subscription, SubscriptionMembership
from juntagrico.util.temporal import get_business_date_range

from .models import Survey, SurveyResult, SurveyResultMember, parts_active_on
from .forms import SurveyForm, SurveyProductFormSet, SurveyResponseForm

DISTRIBUTION_CAP = 10


def results_asking(results, products, on_date):
    """Results whose subscription has a part active on on_date of a bundle of any of the products."""
    parts = parts_active_on(SubscriptionPart.objects.all(), on_date).filter(
        type__bundle__survey_products__in=products
    )
    return results.filter(subscription__parts__in=parts).distinct()


def _q_joined_on(on_date, prefix=''):
    """
    Memberships joined on on_date. Unlike core's joined(), the leave date counts as joined:
    it is the last day of the membership, just like the deactivation date is for the subscription.
    prefix is the path from the queried model to SubscriptionMembership.
    """
    return Q(**{f'{prefix}join_date__lte': on_date}) & (
        Q(**{f'{prefix}leave_date__gte': on_date}) | Q(**{f'{prefix}leave_date__isnull': True})
    )


def _q_still_joining(prefix=''):
    """
    Memberships that haven't ended today, like core's joining().
    A member can be in several waiting subscriptions after one another, this picks the current one.
    prefix as in _q_joined_on().
    """
    today = datetime.date.today()
    return Q(**{f'{prefix}leave_date__gt': today}) | Q(**{f'{prefix}leave_date__isnull': True})


def _survey_members(survey):
    """Members that can take part in the survey: active on its reference date and still active today."""
    return Member.objects.active(survey.reference_date).active()


def reset_results_with_new_questions(survey):
    """Reset submitted results that are now asked about a product they haven't answered, so they are asked again."""
    submitted = survey.results.filter(submitted_at__isnull=False)
    affected = set()
    for product in survey.products.all():
        affected.update(
            results_asking(submitted, [product], survey.reference_date)
            .exclude(product_coverages__product=product)
            .values_list('pk', flat=True)
        )
    return SurveyResult.objects.filter(pk__in=affected).update(
        submitted_at=None, submitted_by=None
    )


@permission_required('juntagrico_pulse.view_survey')
def survey_overview(request):
    surveys = Survey.objects.annotate(
        selected_member_count=Count(
            'results__member_links__member',
            distinct=True,
        )
    ).order_by('-year')

    return render(
        request,
        'juntagrico_pulse/overview.html',
        {'surveys': surveys},
    )


@permission_required('juntagrico_pulse.change_survey')
@require_http_methods(['GET', 'POST'])
def start_survey(request):
    form = SurveyForm(request.POST or None, submit_text='Entwurf erstellen')

    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            survey = form.save()
            reference_date = survey.reference_date

            # collect all subscriptions active on the reference date first, with the members in them on that date
            for subscription in Subscription.objects.active(reference_date).iterator(chunk_size=100):
                SurveyResult.objects.create_with_members(
                    survey=survey,
                    subscription=subscription,
                    members=list(
                        subscription.members
                        # one filter() call, so it applies to the membership in this subscription
                        .filter(_q_joined_on(reference_date, 'subscriptionmembership__'))
                        .active(reference_date)
                        .active()
                    ),
                )

            # collect subscriptions waiting on the reference date
            # and all their members that are still in it and aren't in an active subscription already
            for waiting_subscription in (
                Subscription.objects
                .exclude(activation_date__lte=reference_date)
                # same order as _with_survey_subscriptions, for members in several waiting subscriptions
                .order_by('pk')
                .iterator(chunk_size=100)
            ):
                SurveyResult.objects.create_with_members(
                    survey=survey,
                    subscription=waiting_subscription,
                    members=list(
                        waiting_subscription.members
                        .filter(_q_still_joining('subscriptionmembership__'))
                        .active()
                        .exclude(covered_survey_results__survey=survey)
                    ),
                )

            # collect remaining members without a subscription
            for member in (
                _survey_members(survey)
                .exclude(covered_survey_results__survey=survey)
                .iterator()
            ):
                SurveyResult.objects.create_with_members(
                    survey=survey,
                    members=[member],
                )

        return redirect('juntagrico-pulse:review', survey_id=survey.pk)

    return render(request, 'juntagrico_pulse/start.html', {'form': form})


def get_draft(survey_id):
    survey = get_object_or_404(
        Survey,
        pk=survey_id,
    )
    if survey.status != Survey.Status.DRAFT:
        raise PermissionDenied('Nur Umfrage-Entwürfe können bearbeitet werden.')
    return survey


@permission_required('juntagrico_pulse.change_survey')
@require_http_methods(['GET', 'POST'])
def review_survey(request, survey_id):
    survey = get_draft(survey_id)

    data = request.POST or None
    # a copy, so that rejected input doesn't show up elsewhere on the page, e.g. in the heading
    form = SurveyForm(data, instance=copy.copy(survey), form_tag=False)
    product_formset = SurveyProductFormSet(data, instance=survey, prefix='products')
    # validate both, so that the errors of both are shown at once
    valid = [form.is_valid(), product_formset.is_valid()]
    if request.method == 'POST' and all(valid):
        with transaction.atomic():
            survey = form.save()
            product_formset.save()
            reset_count = reset_results_with_new_questions(survey)
        messages.success(request, 'Änderungen gespeichert!')
        if reset_count:
            messages.warning(
                request,
                f'{reset_count} eingereichte Antwort{pluralize(reset_count, "en")} '
                f'{pluralize(reset_count, "wurde,wurden")} zurückgesetzt, '
                'weil neue Fragen zu Produkten dazugekommen sind. '
                'Sie müssen nach dem Veröffentlichen erneut ausgefüllt werden.',
            )
        return redirect('juntagrico-pulse:review', survey_id=survey.pk)

    results = (
        SurveyResult.objects
        .filter(survey=survey)
        .select_related('subscription')
        .prefetch_related('members')
        .order_by('subscription_id', 'id')
    )

    excluded = list(
        _with_survey_subscriptions(
            _survey_members(survey).exclude(covered_survey_results__survey=survey),
            survey.reference_date,
        )
    )
    for member in excluded:
        member.survey_subscription = _survey_subscription(member)
    submitted_count = results.filter(submitted_at__isnull=False).count()

    # number of results each saved product is asked in, to check the configuration before publishing
    for product_form in product_formset:
        product = product_form.instance
        if product.pk:
            product_form.result_count = results_asking(results, [product], survey.reference_date).count()

    return render(
        request,
        'juntagrico_pulse/review.html',
        {
            'survey': survey,
            'form': form,
            'product_formset': product_formset,
            'results': results,
            'excluded': excluded,
            'submitted_count': submitted_count,
        },
    )


@permission_required('juntagrico_pulse.change_survey')
@require_POST
def add_survey_member(request, survey_id, member_id):
    survey = get_draft(survey_id)

    with transaction.atomic():
        member = get_object_or_404(
            _with_survey_subscriptions(
                _survey_members(survey).select_for_update(),
                survey.reference_date,
            ),
            pk=member_id,
        )

        _add_member_to_survey(survey, member)

    return redirect('juntagrico-pulse:review', survey_id=survey.pk)


def _with_survey_subscriptions(members, on_date):
    """Prefetch what _survey_subscription needs, for the survey's reference date on_date."""
    # filter the memberships themselves: filtering subscriptions by membership dates
    # could match the membership of another member of the same subscription
    memberships = SubscriptionMembership.objects.select_related('subscription')
    return members.prefetch_related(
        # the subscription joined on the reference date, which start_survey groups members under first
        Prefetch(
            'subscriptionmembership_set',
            queryset=memberships.filter(_q_joined_on(on_date)),
            to_attr='survey_joined_memberships',
        ),
        # else the waiting subscriptions, in the same order as in start_survey
        Prefetch(
            'subscriptionmembership_set',
            queryset=memberships.filter(_q_still_joining()).exclude(
                subscription__activation_date__lte=on_date
            ).order_by('subscription__pk'),
            to_attr='survey_waiting_memberships',
        ),
    )


def _survey_subscription(member):
    """
    The subscription whose result the member belongs to, grouped like in start_survey:
    the subscription joined on the reference date, else a waiting one.
    member must come from _with_survey_subscriptions().
    """
    memberships = member.survey_joined_memberships or member.survey_waiting_memberships
    return memberships[0].subscription if memberships else None


def _add_member_to_survey(survey, member):
    """Add the member to the survey unless it is covered already. The member row must be locked."""
    # checked after locking the member, so double submits and stale pages don't cover a member twice
    if SurveyResultMember.objects.filter(result__survey=survey, member=member).exists():
        return
    subscription = _survey_subscription(member)
    if subscription is not None:
        # lock the result so a concurrent remove can't delete it before the member is linked.
        # get_or_create handles a concurrent create of the same result.
        result, _ = SurveyResult.objects.select_for_update().get_or_create(
            survey=survey, subscription=subscription
        )
    else:
        result = SurveyResult.objects.create(survey=survey)
    SurveyResultMember.objects.create(result=result, member=member)


# largest value of the Member primary key column (BigAutoField)
_MAX_PK = 2**63 - 1


def _parse_member_ids(request):
    """Member ids sent by id_action_button, joined with '_'. Invalid values are ignored."""
    return [
        int(member_id)
        for value in request.POST.getlist('member_ids')
        for member_id in value.split('_')
        # check the length first: int() refuses strings of more than 4300 digits
        if member_id.isdecimal() and len(member_id) <= 19 and int(member_id) <= _MAX_PK
    ]


@permission_required('juntagrico_pulse.change_survey')
@require_POST
def add_selected_survey_members(request, survey_id):
    survey = get_draft(survey_id)
    member_ids = _parse_member_ids(request)

    if member_ids:
        with transaction.atomic():
            members = _with_survey_subscriptions(
                # lock in a fixed order so concurrent bulk adds can't deadlock
                _survey_members(survey)
                .select_for_update()
                .filter(pk__in=member_ids)
                .order_by('pk'),
                survey.reference_date,
            )
            for member in members:
                _add_member_to_survey(survey, member)

    return redirect('juntagrico-pulse:review', survey_id=survey.pk)


@permission_required('juntagrico_pulse.change_survey')
@require_POST
def remove_survey_member(request, survey_id, result_id, member_id):
    survey = get_draft(survey_id)

    with transaction.atomic():
        result = get_object_or_404(
            SurveyResult.objects.select_for_update(),
            pk=result_id,
            survey=survey,
        )
        member_link = get_object_or_404(
            SurveyResultMember,
            result=result,
            member_id=member_id,
        )
        member_link.delete()

        if not result.member_links.exists():
            result.delete()

    return redirect('juntagrico-pulse:review', survey_id=survey.pk)


@permission_required('juntagrico_pulse.change_survey')
@require_POST
def remove_selected_survey_members(request, survey_id):
    survey = get_draft(survey_id)
    member_ids = _parse_member_ids(request)

    if member_ids:
        with transaction.atomic():
            member_links = SurveyResultMember.objects.filter(
                result__survey=survey,
                member_id__in=member_ids,
            )
            result_ids = set(member_links.values_list('result_id', flat=True))
            # lock the results first, like remove_survey_member and _add_member_to_survey,
            # so no member is added to a result while it is deleted
            list(
                SurveyResult.objects.select_for_update()
                .filter(pk__in=result_ids)
                .order_by('pk')
            )
            member_links.filter(result_id__in=result_ids).delete()
            SurveyResult.objects.filter(
                pk__in=result_ids,
                member_links__isnull=True,
            ).delete()

    return redirect('juntagrico-pulse:review', survey_id=survey.pk)


@permission_required('juntagrico_pulse.change_survey')
@require_POST
def publish_survey(request, survey_id):
    with transaction.atomic():
        survey = get_object_or_404(
            Survey,
            pk=survey_id,
        )

        # Prevent publishing an empty survey.
        if not SurveyResultMember.objects.filter(result__survey=survey).exists():
            messages.error(
                request,
                f'Eine Umfrage muss mindestens ein ausgewähltes {Config.vocabulary("member")} haben.',
            )
            return redirect('juntagrico-pulse:review', survey_id=survey.pk)

        survey.status = Survey.Status.PUBLISHED
        survey.save(update_fields=['status'])

        if not results_asking(survey.results.all(), survey.products.all(), survey.reference_date).exists():
            messages.warning(
                request,
                'Es werden keine Fragen zum Versorgungsgrad gestellt, '
                'weil kein Produkt zu einem am Stichtag aktiven Bestandteil passt.',
            )

    return redirect('juntagrico-pulse:results', survey_id=survey.pk)


@permission_required('juntagrico_pulse.change_survey')
@require_POST
def draft_survey(request, survey_id):
    with transaction.atomic():
        survey = get_object_or_404(
            Survey.objects.select_for_update(),
            pk=survey_id,
            status=Survey.Status.PUBLISHED,
        )
        survey.status = Survey.Status.DRAFT
        survey.save(update_fields=['status'])

    return redirect('juntagrico-pulse:review', survey_id=survey.pk)


@login_required
@require_http_methods(['GET', 'POST'])
def fill_survey(request, survey_id):
    member = request.user.member
    next_url = request.GET.get('next', '')

    result = get_object_or_404(
        SurveyResult.objects.select_related('survey'),
        survey_id=survey_id,
        survey__status=Survey.Status.PUBLISHED,
        member_links__member=member,
    )

    business_year_start, business_year_end = get_business_date_range(result.survey.year)
    today = datetime.date.today()
    season_ended = business_year_end < today
    members = list(result.members.order_by('first_name', 'last_name'))
    plural = len(members) > 1
    products = list(result.products())
    form_kwargs = {'products': products, 'season_ended': season_ended, 'plural': plural}

    if request.method == 'POST':
        with transaction.atomic():
            result = get_object_or_404(
                SurveyResult.objects.select_for_update().select_related('survey'),
                pk=result.pk,
                survey__status=Survey.Status.PUBLISHED,
                member_links__member=member,
            )

            form = SurveyResponseForm(request.POST, instance=result, **form_kwargs)
            if form.is_valid():
                form.instance.submitted_at = timezone.now()
                form.instance.submitted_by = member
                form.save()

                if url_has_allowed_host_and_scheme(
                    next_url,
                    allowed_hosts={request.get_host()},
                    require_https=request.is_secure(),
                ):
                    return redirect(next_url)

                return redirect('home')
    else:
        form = SurveyResponseForm(instance=result, **form_kwargs)

    return render(
        request,
        'juntagrico_pulse/fill.html',
        {
            'survey': result.survey,
            'result': result,
            'form': form,
            'products': products,
            'business_year_start': business_year_start,
            'business_year_end': business_year_end,
            'season_started': business_year_start <= today,
            'season_ended': season_ended,
            'members': members,
            'plural': plural,
            'already_submitted': result.submitted_at is not None,
        },
    )


@permission_required('juntagrico_pulse.view_survey')
def survey_results(request, survey_id):
    survey = get_object_or_404(
        Survey,
        pk=survey_id,
    )

    results = SurveyResult.objects.filter(survey=survey)
    completed = results.filter(submitted_at__isnull=False)

    stats = results.aggregate(
        completed_subscriptions=Count(
            'pk',
            filter=Q(
                subscription__isnull=False,
                submitted_at__isnull=False,
            ),
        ),
        pending_subscriptions=Count(
            'pk',
            filter=Q(
                subscription__isnull=False,
                submitted_at__isnull=True,
            ),
        ),
        completed_members=Count(
            'pk',
            filter=Q(
                subscription__isnull=True,
                submitted_at__isnull=False,
            ),
        ),
        pending_members=Count(
            'pk',
            filter=Q(
                subscription__isnull=True,
                submitted_at__isnull=True,
            ),
        ),
    )

    stats['completed'] = stats['completed_subscriptions'] + stats['completed_members']
    stats['pending'] = stats['pending_subscriptions'] + stats['pending_members']

    participation_summary = completed.aggregate(
        total=Sum('participation_level'),
        average=Avg('participation_level'),
    )

    people_summary = completed.aggregate(
        adults=Sum('people_eating_product'),
        children=Sum('children_eating_product'),
    )

    # per product: people eating it and the coverage, weighted by people
    submitted = Q(coverages__result__submitted_at__isnull=False)
    # an admin may have left a count empty
    adults = Coalesce(F('coverages__result__people_eating_product'), 0)
    children = Coalesce(F('coverages__result__children_eating_product'), 0)
    products = list(
        survey.products.annotate(
            people=Sum(adults + children, filter=submitted, default=0),
            children=Sum(children, filter=submitted, default=0),
            fed_people=Sum(
                (adults + children) * F('coverages__percent') / 100.0,
                filter=submitted,
                default=0,
                output_field=FloatField(),
            ),
        )
    )
    for product in products:
        product.adults = product.people - product.children
        product.average_percent = (
            product.fed_people / product.people * 100 if product.people else None
        )

    counts = {
        row['participation_level']: row['count']
        for row in completed
        .exclude(participation_level=None)
        .values('participation_level')
        .annotate(count=Count('id'))
    }

    # one bar per level, with large levels grouped into a single last bar
    distribution = []
    if counts:
        distribution = [
            {
                'participation_level': value,
                'count': counts.get(value, 0),
            }
            for value in range(min(max(counts), DISTRIBUTION_CAP - 1) + 1)
        ]
        over_cap = sum(
            count for value, count in counts.items() if value >= DISTRIBUTION_CAP
        )
        if over_cap:
            distribution.append({
                'participation_level': f'{DISTRIBUTION_CAP}+',
                'count': over_cap,
            })

    return render(
        request,
        'juntagrico_pulse/results.html',
        {
            'survey': survey,
            'stats': stats,
            'participation_summary': participation_summary,
            'people_summary': people_summary,
            'products': products,
            'distribution': distribution,
        },
    )


@permission_required('juntagrico_pulse.view_survey')
def survey_individual_results(request, survey_id):
    survey = get_object_or_404(
        Survey,
        pk=survey_id,
    )

    results = (
        SurveyResult.objects
        .filter(survey=survey)
        .select_related('subscription', 'submitted_by')
        .prefetch_related('members', 'product_coverages__product')
    )

    return render(
        request,
        'juntagrico_pulse/individual_results.html',
        {
            'survey': survey,
            'results': results,
        },
    )


@permission_required('juntagrico_pulse.change_survey')
@require_POST
def close_survey(request, survey_id):
    with transaction.atomic():
        survey = get_object_or_404(
            Survey.objects.select_for_update(),
            pk=survey_id,
            status=Survey.Status.PUBLISHED,
        )
        survey.status = Survey.Status.CLOSED
        survey.save(update_fields=['status'])

    return redirect('juntagrico-pulse:results', survey_id=survey.pk)
