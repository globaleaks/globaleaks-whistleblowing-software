from sqlalchemy.orm import aliased
from sqlalchemy.sql.expression import func, and_, false
from nacl.encoding import Base64Encoder
from globaleaks import models
from globaleaks.handlers.auditlog import decrypt_log_data
from globaleaks.handlers.base import BaseHandler
from globaleaks.models.config import DEFAULT_PROFILE_ID, db_get_config_variable, db_get_pid, db_set_config_variable
from globaleaks.orm import transact, tw
from twisted.internet.defer import inlineCallbacks
import json
import re
from datetime import datetime, timedelta
from globaleaks.rest import errors, requests
from globaleaks.utils.crypto import GCE
from globaleaks.utils.utility import uuid4
from nacl.exceptions import CryptoError


def _empty_time_metrics():
    return {
        "avg_opening_time_hours": 0,
        "avg_first_reply_time_hours": 0,
        "avg_closure_time_hours": 0,
        "avg_exchanges_per_report": 0,
        "total_exchanges": 0,
        "reports_with_exchanges": 0
    }


def _hours_between(later, earlier):
    if later is None or earlier is None:
        return None
    try:
        return (later - earlier).total_seconds() / 3600.0
    except (TypeError, AttributeError):
        return None


def _round_time_metric(hours):
    if hours is None:
        return 0

    return round(hours, 4)


def _get_status_from_audit_log_data(log_data):
    if isinstance(log_data, dict):
        return log_data.get('status')

    if isinstance(log_data, str):
        try:
            parsed = json.loads(log_data)
        except (TypeError, ValueError):
            return None

        if isinstance(parsed, dict):
            return parsed.get('status')

    return None


def _parse_filters(raw_filters):
    if raw_filters in (None, b'', ''):
        return None

    if isinstance(raw_filters, (bytes, bytearray)):
        try:
            raw_filters = raw_filters.decode('utf-8')
        except Exception:
            raise errors.InputValidationError("Invalid request body encoding")

    if isinstance(raw_filters, str):
        try:
            raw_filters = json.loads(raw_filters)
        except Exception:
            raise errors.InputValidationError("Invalid JSON body")

    if raw_filters is None:
        return None

    if not isinstance(raw_filters, dict):
        raise errors.InputValidationError("Filters payload must be a JSON object")

    return raw_filters


def _strptime_any(text, date_formats):
    """
    Return the date a text carries in one of the given formats, None when in none

    :param text: The text carrying the date
    :param date_formats: The formats the date is looked for in
    """
    for date_format in date_formats:
        try:
            return datetime.strptime(text, date_format)
        except ValueError:
            continue

    return None


def _parse_filter_date_str(text, field_name):
    """
    Return the date a filter carries as a text

    :param text: The text carrying the date, already stripped
    :param field_name: The name of the filter, named in the error it raises
    """
    if not text:
        return None

    if text.isdigit():
        timestamp = float(text)
        return datetime.fromtimestamp(timestamp / 1000.0 if timestamp > 10**11 else timestamp)

    parsed = _strptime_any(text, ('%Y-%m-%d', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M:%S.%f'))
    if parsed is not None:
        return parsed

    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00')).replace(tzinfo=None)
    except ValueError:
        raise errors.InputValidationError(f"Invalid {field_name} format")


def _parse_filter_date(value, field_name):
    if value in (None, ''):
        return None

    if isinstance(value, datetime):
        return value

    if isinstance(value, (int, float)):
        timestamp = value / 1000.0 if value > 10**11 else value
        return datetime.fromtimestamp(timestamp)

    if isinstance(value, str):
        return _parse_filter_date_str(value.strip(), field_name)

    raise errors.InputValidationError(f"Invalid {field_name} type")


def _context_name_candidates(context_name):
    candidates = set()
    if isinstance(context_name, dict):
        for value in context_name.values():
            if isinstance(value, str) and value.strip():
                candidates.add(value.strip())
        if isinstance(context_name.get('en'), str) and context_name.get('en').strip():
            candidates.add(context_name.get('en').strip())
    elif isinstance(context_name, str) and context_name.strip():
        candidates.add(context_name.strip())

    return candidates


def _normalize_channel_filters(channel_filter):
    raw_values = channel_filter if isinstance(channel_filter, list) else [channel_filter]
    normalized_values = set()

    for value in raw_values:
        if isinstance(value, dict):
            maybe_id = value.get('id')
            maybe_label = value.get('label')
            if maybe_id:
                normalized_values.add(str(maybe_id).strip())
            if isinstance(maybe_label, dict):
                normalized_values.update(_context_name_candidates(maybe_label))
            elif isinstance(maybe_label, str) and maybe_label.strip():
                normalized_values.add(maybe_label.strip())
        elif isinstance(value, str) and value.strip():
            normalized_values.add(value.strip())
        elif value is not None:
            normalized_values.add(str(value).strip())

    return normalized_values


def _context_display_label(context_name):
    if isinstance(context_name, dict):
        english = context_name.get('en')
        if isinstance(english, str) and english.strip():
            return english.strip()
        for value in context_name.values():
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ''

    if isinstance(context_name, str):
        return context_name.strip()

    return str(context_name).strip() if context_name is not None else ''


def _localized_label(value, language='en'):
    if isinstance(value, dict):
        lang_value = value.get(language)
        if isinstance(lang_value, str) and lang_value.strip():
            return lang_value.strip()

        english = value.get('en')
        if isinstance(english, str) and english.strip():
            return english.strip()

        for localized_value in value.values():
            if isinstance(localized_value, str) and localized_value.strip():
                return localized_value.strip()

        return ''

    if isinstance(value, str):
        return value.strip()

    return str(value).strip() if value is not None else ''


def _entry_is_option_selected(flag):
    return flag is True or (isinstance(flag, str) and flag.strip().lower() == 'true')


def _extract_entry_answer_value(field_type, entry):
    if field_type == 'checkbox':
        # A checkbox answer has no single 'value': each option is stored as a
        # separate flag keyed by its option id (bool True or the string 'True').
        return [option_id for option_id, flag in entry.items()
                if re.match(requests.uuid_regexp, option_id) and _entry_is_option_selected(flag)]

    return entry.get('value')


def _collect_answer_entries(answer_map):
    """
    Collect the first entry of every field answered, at any depth

    :param answer_map: The answers of a questionnaire
    :return: The first entry of each field, by field id
    """
    collected = {}
    if not isinstance(answer_map, dict):
        return collected

    for field_id, entries in answer_map.items():
        if not re.match(requests.uuid_regexp, field_id) or not isinstance(entries, list) or not entries:
            continue

        first_entry = entries[0]
        if isinstance(first_entry, dict):
            collected[field_id] = first_entry
            collected.update(_collect_answer_entries(first_entry))

    return collected


def _db_get_statistical_fields(session, tid, field_ids):
    """
    Describe some fields by what makes them statistical: their own flag and, for a choice
    referencing a template, the flag of the template

    :param session: An ORM session
    :param tid: A tenant ID
    :param field_ids: The fields
    :return: The description of each field, by field id
    """
    template_field = aliased(models.Field)
    rows = session.query(models.Field.id, models.Field.type, models.Field.template_id, models.Field.instance, models.Field.statistical, template_field.statistical) \
                  .outerjoin(template_field, template_field.id == models.Field.template_id) \
                  .filter(models.Field.tid.in_({1, tid}), models.Field.id.in_(field_ids)) \
                  .all()

    return {field_id: {'type': field_type, 'template_id': template_id, 'instance': instance, 'field_statistical': field_statistical, 'template_statistical': template_statistical}
            for field_id, field_type, template_id, instance, field_statistical, template_statistical in rows}


def _statistical_answer(field_data, entry):
    """
    Return the statistical value of an answer and the template it counts for too, if any

    :param field_data: The description of the field answered
    :param entry: The answer
    :return: The value, None when the answer is not statistical, and the template
    """
    is_template_choice = (field_data['type'] in models.STATISTICAL_CHOICE_TYPES and field_data['instance'] == 'reference' and field_data['template_id'])
    counts_for_template = is_template_choice and bool(field_data['template_statistical'])
    if not (bool(field_data['field_statistical']) or counts_for_template):
        return None, None

    answer_value = _extract_entry_answer_value(field_data['type'], entry)
    if answer_value in (None, '', []):
        return None, None

    return answer_value, field_data['template_id'] if counts_for_template else None


def extract_statistical_data(session, tid:int, answers:dict):
    answer_entries = _collect_answer_entries(answers)
    if not answer_entries:
        return {}

    statistical_fields_by_id = _db_get_statistical_fields(session, tid, list(answer_entries.keys()))

    answers_dict = dict()
    for k, entry in answer_entries.items():
        field_data = statistical_fields_by_id.get(k)
        if field_data is None:
            continue

        answer_value, template_id = _statistical_answer(field_data, entry)
        if answer_value is None:
            continue

        answers_dict[k] = answer_value

        if template_id:
            answers_dict.setdefault(f'template:{template_id}', answer_value)

    return answers_dict


def _decrypt_answers(answers, crypto_stat_tip_prv_key, stat_prv_key, tip_keys, itip_id):
    """
    Return the answers of a report as the statistics read them: in the clear, or decrypted through
    the copy of the key of the report kept for the statistical key; empty when they cannot be read

    :param answers: The answers as stored
    :param crypto_stat_tip_prv_key: The key of the report encrypted to the statistical key
    :param stat_prv_key: The statistical private key of the analyst
    :param tip_keys: The keys of the reports already decrypted, by report
    :param itip_id: The report
    """
    if isinstance(answers, dict):
        return answers

    if not isinstance(answers, str) or not crypto_stat_tip_prv_key or not stat_prv_key:
        return {}

    try:
        if itip_id not in tip_keys:
            tip_keys[itip_id] = GCE.asymmetric_decrypt(stat_prv_key, Base64Encoder.decode(crypto_stat_tip_prv_key.encode()))

        parsed = json.loads(GCE.asymmetric_decrypt(tip_keys[itip_id], Base64Encoder.decode(answers.encode())).decode())
    except (ValueError, CryptoError):
        return {}

    return parsed if isinstance(parsed, dict) else {}


def _get_user_stat_prv_key(session, tid, user_id, user_cc):
    if not user_id or not user_cc:
        return None

    encrypted_stat_key = session.query(models.User.crypto_global_stat_prv_key) \
                                .filter(models.User.id == user_id,
                                        models.User.tid == tid) \
                                .one_or_none()

    if not encrypted_stat_key or not encrypted_stat_key[0]:
        return None

    try:
        return GCE.asymmetric_decrypt(user_cc, Base64Encoder.decode(encrypted_stat_key[0].encode()))
    except (ValueError, CryptoError):
        return None


def db_get_statistical_questions(session, tid, language='en'):
    """
    Return the questions the statistics account for: the question templates of

    :param session: An ORM session
    :param tid: A tenant ID
    :param language: The language of the serialization
    :return: The questions, by the ID of their template
    """
    template_rows = session.query(models.Field.id, models.Field.label) \
                           .filter(models.Field.tid.in_({1, tid}),
                                   models.Field.instance == 'template',
                                   models.Field.fieldgroup_id.is_(None),
                                   models.Field.type.in_(models.STATISTICAL_CHOICE_TYPES),
                                   models.Field.statistical == True) \
                           .all()

    questions = {
        str(template_id): {
            'template_id': str(template_id),
            'title': _localized_label(label, language),
            'options': []
        } for template_id, label in template_rows
    }

    if not questions:
        return questions

    option_rows = session.query(models.FieldOption.field_id, models.FieldOption.id, models.FieldOption.label) \
                         .filter(models.FieldOption.field_id.in_(list(questions))) \
                         .all()

    for field_id, option_id, option_label in option_rows:
        option_id_str = str(option_id)
        questions[str(field_id)]['options'].append({
            'id': option_id_str,
            'label': _localized_label(option_label, language) or option_id_str
        })

    return questions


def db_get_metric_catalog(session, tid, language='en'):
    """
    Return the metrics a template is composed of, carrying no value

    :param session: An ORM session
    :param tid: A tenant ID
    :param language: The language of the serialization
    :return: The catalog of the metrics of the site
    """
    questions = db_get_statistical_questions(session, tid, language)

    return {
        'question_template_dropdown_metrics': [{
            'id': 'question_template_dropdown_{}'.format(question['template_id']),
            'template_id': question['template_id'],
            'title': question['title'] or question['template_id'],
            'options': question['options']
        } for question in sorted(questions.values(), key=lambda q: (q['title'] or '').lower())]
    }


def _stat_answer_template_id(answer_key, field_to_template, template_metrics, stat_answers_dict):
    """
    Return the question template an answer counts towards, None when it counts for none

    An answer is keyed by its template, by the field that carries it or by the
    template identifier alone; a key that is not the explicit template one is
    ignored when the explicit one is present, so that an answer is counted once.

    :param answer_key: The key of the answer among the statistical ones
    :param field_to_template: The map from the fields to the templates they instance
    :param template_metrics: The metrics being accumulated, keyed by template
    :param stat_answers_dict: The statistical answers of the report
    """
    key_is_field_mapping = False

    if answer_key.startswith('template:'):
        template_id = answer_key.split('template:', 1)[1]
    elif answer_key in field_to_template:
        template_id = field_to_template[answer_key]
        key_is_field_mapping = True
    elif answer_key in template_metrics:
        template_id = answer_key
    else:
        return None

    if template_id not in template_metrics:
        return None

    if (key_is_field_mapping or answer_key == template_id) and f'template:{template_id}' in stat_answers_dict:
        return None

    return template_id


def _tally_stat_answer(metric_data, answer_value):
    """
    Count an answer among the metrics of the question template it belongs to

    :param metric_data: The metrics of the question template
    :param answer_value: The answer, one option or the list of the selected ones
    """
    # checkbox answers carry a list of selected option ids; single-choice
    # answers (selectbox/multichoice) carry a single option id.
    selected_values = answer_value if isinstance(answer_value, list) else [answer_value]

    for selected_value in selected_values:
        if selected_value in (None, ''):
            continue

        answer_value_key = str(selected_value)
        metric_data['total_answers'] += 1

        if answer_value_key not in metric_data['option_counts']:
            metric_data['option_counts'][answer_value_key] = 0
            metric_data['option_labels'][answer_value_key] = answer_value_key

        metric_data['option_counts'][answer_value_key] += 1


def _serialize_dropdown_metrics(template_metrics):
    """
    Return the accumulated metrics as the catalog the client renders

    :param template_metrics: The metrics accumulated, keyed by question template
    """
    dropdown_metrics = []

    for template_id, metric_data in sorted(template_metrics.items(), key=lambda x: x[1]['title'].lower()):
        total_answers = metric_data['total_answers']

        option_entries = [{
            'id': option_id,
            'label': metric_data['option_labels'].get(option_id, option_id),
            'count': count,
            'percentage': round((count * 100.0 / total_answers), 1) if total_answers else 0
        } for option_id, count in sorted(metric_data['option_counts'].items(), key=lambda x: x[1], reverse=True)]

        dropdown_metrics.append({
            'id': f'question_template_dropdown_{template_id}',
            'template_id': template_id,
            'title': metric_data['title'] or template_id,
            'total_answers': total_answers,
            'options': option_entries
        })

    return dropdown_metrics


def calculate_dropdown_template_metrics(session, tid, filtered_tips_subquery, language='en', user_id=None, user_cc=None):
    questions = db_get_statistical_questions(session, tid, language)
    if not questions:
        return []

    template_ids = list(questions)
    template_metrics = {
        template_id: {
            'template_id': template_id,
            'title': question['title'],
            'option_labels': {option['id']: option['label'] for option in question['options']},
            'option_counts': {option['id']: 0 for option in question['options']},
            'total_answers': 0
        } for template_id, question in questions.items()
    }

    field_template_rows = session.query(models.Field.id, models.Field.template_id) \
                                 .filter(models.Field.tid.in_({1, tid}),
                                         models.Field.type.in_(models.STATISTICAL_CHOICE_TYPES),
                                         models.Field.template_id.in_(template_ids)) \
                                 .all()

    field_to_template = {
        str(field_id): str(template_id)
        for field_id, template_id in field_template_rows
    }

    stat_prv_key = _get_user_stat_prv_key(session, tid, user_id, user_cc)
    # The answers are opened in the transaction and only what the statistical questions, as they are
    # configured now, count of them leaves it; the reports an exchange files are not accounted for
    rows = session.query(models.InternalTipAnswers.internaltip_id,
                         models.InternalTipAnswers.answers,
                         models.InternalTip.crypto_stat_tip_prv_key) \
                  .join(filtered_tips_subquery, filtered_tips_subquery.c.id == models.InternalTipAnswers.internaltip_id) \
                  .join(models.InternalTip, models.InternalTip.id == models.InternalTipAnswers.internaltip_id) \
                  .filter(models.InternalTip.type.notin_(('request', 'exchange'))) \
                  .all()

    tip_keys = {}
    for itip_id, answers, crypto_stat_tip_prv_key in rows:
        answers = _decrypt_answers(answers, crypto_stat_tip_prv_key, stat_prv_key, tip_keys, itip_id)
        stat_answers_dict = extract_statistical_data(session, tid, answers)
        if not stat_answers_dict:
            continue

        for answer_key, answer_value in stat_answers_dict.items():
            if answer_value in (None, ''):
                continue

            template_id = _stat_answer_template_id(str(answer_key).strip(), field_to_template, template_metrics, stat_answers_dict)
            if template_id is not None:
                _tally_stat_answer(template_metrics[template_id], answer_value)

    return _serialize_dropdown_metrics(template_metrics)


def _get_filtered_tips_subquery(session, tid, filters):
    filtered_tips_query = session.query(models.InternalTip.id).filter(models.InternalTip.tid == tid)
    filtered_tips_query = apply_filters_to_query(session, filtered_tips_query, filters, tid)
    return filtered_tips_query.subquery()


def _count_filtered_tips(session, tid, filtered_tips_subquery, *extra_conditions):
    query = session.query(func.count(models.InternalTip.id)) \
                   .join(filtered_tips_subquery, filtered_tips_subquery.c.id == models.InternalTip.id) \
                   .filter(models.InternalTip.tid == tid)

    if extra_conditions:
        query = query.filter(*extra_conditions)

    return query.scalar() or 0


def _count_identity_tips(session, tid, filtered_tips_subquery, equals_creation_date):
    creation_date_condition = models.InternalTipData.creation_date == models.InternalTip.creation_date \
        if equals_creation_date else \
        models.InternalTipData.creation_date != models.InternalTip.creation_date

    return session.query(func.count(func.distinct(models.InternalTip.id))) \
                  .join(filtered_tips_subquery, filtered_tips_subquery.c.id == models.InternalTip.id) \
                  .join(models.InternalTipData,
                        and_(models.InternalTipData.internaltip_id == models.InternalTip.id,
                             models.InternalTipData.key == 'whistleblower_identity',
                             creation_date_condition)) \
                  .filter(models.InternalTip.tid == tid) \
                  .scalar() or 0


def _filtered_context_ids(session, tid, channel_filter):
    """
    Return the channels a filter names, by identity or by name

    :param session: An ORM session
    :param tid: The tenant the channels belong to
    :param channel_filter: The channels the filter names
    """
    channel_values = _normalize_channel_filters(channel_filter)

    contexts = session.query(models.Context.id, models.Context.name).filter(models.Context.tid == tid).all()

    context_id_list = []
    for ctx_id, ctx_name in contexts:
        ctx_name_values = _context_name_candidates(ctx_name)
        if str(ctx_id) in channel_values or bool(ctx_name_values.intersection(channel_values)):
            context_id_list.append(ctx_id)

    return context_id_list


def _filter_date_to(date_to_value):
    """
    Return the instant a date filter ends at, the whole day when it names a day

    :param date_to_value: The end of the interval, as the filter carries it
    """
    date_to = _parse_filter_date(date_to_value, 'date_to')

    if isinstance(date_to_value, str):
        date_to_text = date_to_value.strip()
        if date_to_text and len(date_to_text) == 10 and date_to_text[4] == '-' and date_to_text[7] == '-':
            date_to = date_to + timedelta(days=1)

    return date_to


def apply_filters_to_query(session, query, filters, tid):
    if not filters:
        return query

    if 'context_id' in filters and filters['context_id']:
        query = query.filter(models.InternalTip.context_id == filters['context_id'])

    if 'channel' in filters and filters['channel']:
        context_id_list = _filtered_context_ids(session, tid, filters['channel'])

        if context_id_list:
            query = query.filter(models.InternalTip.context_id.in_(context_id_list))
        else:
            query = query.filter(false())

    if 'date_from' in filters and filters['date_from']:
        date_from = _parse_filter_date(filters['date_from'], 'date_from')
        query = query.filter(models.InternalTip.creation_date >= date_from)

    if 'date_to' in filters and filters['date_to']:
        query = query.filter(models.InternalTip.creation_date < _filter_date_to(filters['date_to']))

    return query


def _average(values):
    return sum(values) / len(values) if values else 0


def _db_first_status_dates(session, tid, filtered_tips_subquery, stat_prv_key=None):
    """
    Return, by report, the date of its first opening and the one of its first closure; the changes
    of status encrypted with the key of the report are read through its copy kept for the
    statistical key
    """
    first_opened_by_tip = {}
    first_closed_by_tip = {}
    tip_keys = {}
    status_logs = session.query(
        models.AuditLog.object_id,
        models.AuditLog.date,
        models.AuditLog.data,
        models.AuditLog.crypto_key,
        models.InternalTip.crypto_stat_tip_prv_key
    ).join(
        filtered_tips_subquery, filtered_tips_subquery.c.id == models.AuditLog.object_id
    ).join(
        models.InternalTip, models.InternalTip.id == models.AuditLog.object_id
    ).filter(
        and_(
            models.AuditLog.tid == tid,
            models.AuditLog.type == 'update_report_status'
        )
    ).order_by(models.AuditLog.date.asc()).all()

    for object_id, log_date, log_data, crypto_key, crypto_stat_tip_prv_key in status_logs:
        if crypto_key == 'tip':
            log_data = _decrypt_status_log_data(log_data, crypto_stat_tip_prv_key, stat_prv_key, tip_keys, object_id)

        status = _get_status_from_audit_log_data(log_data)
        if status == 'opened' and object_id not in first_opened_by_tip:
            first_opened_by_tip[object_id] = log_date
        elif status == 'closed' and object_id not in first_closed_by_tip:
            first_closed_by_tip[object_id] = log_date

    return first_opened_by_tip, first_closed_by_tip


def _processing_times(tip_creation_map, first_opened_by_tip, first_closed_by_tip):
    """
    Return the hours the reports took to be opened and the ones they took to be closed
    """
    opening_times = []
    closure_times = []
    for tip_id, creation_date in tip_creation_map.items():
        opened_date = first_opened_by_tip.get(tip_id)
        closed_date = first_closed_by_tip.get(tip_id)

        opening_hours = _hours_between(opened_date, creation_date)
        if opening_hours is not None:
            opening_times.append(opening_hours)

        closure_start_date = opened_date or creation_date
        closure_hours = _hours_between(closed_date, closure_start_date)
        if closure_hours is not None:
            closure_times.append(closure_hours)

    return opening_times, closure_times


def _db_first_recipient_replies(session, tid, filtered_tips_subquery):
    """
    Return, by report, the date of the first reply to the whistleblower: the first public content
    authored by a recipient, a comment or an uploaded file
    """
    first_receiver_comment_rows = session.query(
        models.Comment.internaltip_id,
        func.min(models.Comment.creation_date)
    ).join(
        models.InternalTip, models.Comment.internaltip_id == models.InternalTip.id
    ).join(
        filtered_tips_subquery, filtered_tips_subquery.c.id == models.InternalTip.id
    ).filter(
        and_(
            models.InternalTip.tid == tid,
            models.Comment.author_id.isnot(None),
            models.Comment.visibility == 0
        )
    ).group_by(models.Comment.internaltip_id).all()

    first_receiver_file_rows = session.query(
        models.ReceiverFile.internaltip_id,
        func.min(models.ReceiverFile.creation_date)
    ).join(
        models.InternalTip, models.ReceiverFile.internaltip_id == models.InternalTip.id
    ).join(
        filtered_tips_subquery, filtered_tips_subquery.c.id == models.InternalTip.id
    ).filter(
        and_(
            models.InternalTip.tid == tid,
            models.ReceiverFile.visibility == 0
        )
    ).group_by(models.ReceiverFile.internaltip_id).all()

    first_recipient_reply_by_tip = {}
    for internaltip_id, first_date in first_receiver_comment_rows + first_receiver_file_rows:
        current = first_recipient_reply_by_tip.get(internaltip_id)
        if current is None or first_date < current:
            first_recipient_reply_by_tip[internaltip_id] = first_date

    return first_recipient_reply_by_tip


def _db_exchange_counts(session, tid, filtered_tips_subquery):
    """
    Return the number of comments of each report that carries some
    """
    return session.query(
        models.Comment.internaltip_id,
        func.count(models.Comment.id).label('cnt')
    ).join(
        models.InternalTip, models.Comment.internaltip_id == models.InternalTip.id
    ).join(
        filtered_tips_subquery, filtered_tips_subquery.c.id == models.InternalTip.id
    ).filter(
        models.InternalTip.tid == tid
    ).group_by(models.Comment.internaltip_id).all()


def _decrypt_status_log_data(log_data, crypto_stat_tip_prv_key, stat_prv_key, tip_keys, itip_id):
    """
    Return the data of a change of status encrypted with the key of its report, None when it
    cannot be read
    """
    if not crypto_stat_tip_prv_key or not stat_prv_key:
        return None

    try:
        if itip_id not in tip_keys:
            tip_keys[itip_id] = GCE.asymmetric_decrypt(stat_prv_key, Base64Encoder.decode(crypto_stat_tip_prv_key.encode()))
    except (ValueError, CryptoError):
        return None

    return decrypt_log_data(tip_keys[itip_id], log_data)


def calculate_time_based_metrics(session, tid, filtered_tips_subquery, stat_prv_key=None):
    tip_rows = session.query(
        models.InternalTip.id,
        models.InternalTip.creation_date
    ).join(
        filtered_tips_subquery, filtered_tips_subquery.c.id == models.InternalTip.id
    ).filter(
        models.InternalTip.tid == tid
    ).all()
    if not tip_rows:
        return _empty_time_metrics()

    tip_creation_map = {tip_id: creation_date for tip_id, creation_date in tip_rows}

    first_opened_by_tip, first_closed_by_tip = _db_first_status_dates(session, tid, filtered_tips_subquery, stat_prv_key)
    opening_times, closure_times = _processing_times(tip_creation_map, first_opened_by_tip, first_closed_by_tip)

    response_times = []
    for internaltip_id, first_reply_date in _db_first_recipient_replies(session, tid, filtered_tips_subquery).items():
        hours = _hours_between(first_reply_date, tip_creation_map.get(internaltip_id))
        if hours is not None:
            response_times.append(hours)

    exchange_data = _db_exchange_counts(session, tid, filtered_tips_subquery)
    total_exchanges = sum(cnt for _, cnt in exchange_data)
    num_tips_with_exchanges = len(exchange_data)
    avg_exchanges_per_tip = total_exchanges / num_tips_with_exchanges if num_tips_with_exchanges > 0 else 0

    return {
        "avg_opening_time_hours": _round_time_metric(_average(opening_times)),
        "avg_first_reply_time_hours": _round_time_metric(_average(response_times)),
        "avg_closure_time_hours": _round_time_metric(_average(closure_times)),
        "avg_exchanges_per_report": round(avg_exchanges_per_tip, 2),
        "total_exchanges": total_exchanges,
        "reports_with_exchanges": num_tips_with_exchanges
    }


def db_get_stats(session, tid, filters=None, language='en', user_id=None, user_cc=None):
    filtered_tips_subquery = _get_filtered_tips_subquery(session, tid, filters)

    reports_count = _count_filtered_tips(session, tid, filtered_tips_subquery)
    num_tips_no_access = _count_filtered_tips(session, tid, filtered_tips_subquery, models.InternalTip.access_count == 0)
    num_tips_mobile = _count_filtered_tips(session, tid, filtered_tips_subquery, models.InternalTip.mobile.is_(True))
    num_tips_tor = _count_filtered_tips(session, tid, filtered_tips_subquery, models.InternalTip.tor.is_(True))

    num_subscribed_tips = _count_identity_tips(session, tid, filtered_tips_subquery, equals_creation_date=True)
    num_initially_anonymous_tips = _count_identity_tips(session, tid, filtered_tips_subquery, equals_creation_date=False)

    num_anonymous_tips = max(0, reports_count - num_subscribed_tips - num_initially_anonymous_tips)
    time_metrics = calculate_time_based_metrics(session, tid, filtered_tips_subquery,
                                                _get_user_stat_prv_key(session, tid, user_id, user_cc))

    stats = {
        "reports_count": reports_count,
        "reports_with_no_access": num_tips_no_access,
        "reports_anonymous": num_anonymous_tips,
        "reports_subscribed": num_subscribed_tips,
        "reports_initially_anonymous": num_initially_anonymous_tips,
        "reports_mobile": num_tips_mobile,
        "reports_tor": num_tips_tor
    }

    stats["question_template_dropdown_metrics"] = calculate_dropdown_template_metrics(
        session,
        tid,
        filtered_tips_subquery=filtered_tips_subquery,
        language=language,
        user_id=user_id,
        user_cc=user_cc
    )
    stats.update(time_metrics)
    return stats


@transact
def get_stats(session, tid, filters=None, language='en', user_id=None, user_cc=None):
    return db_get_stats(session, tid, filters, language, user_id, user_cc)


# The template of the platform is designated by a conventional identifier, so
# that it can be recognized wherever it is presented and replaced in the future
DEFAULT_TEMPLATE_ID = 'globaleaks'


def empty_template_data():
    """
    Return the configuration of a template holding no metric: a template is
    """
    return {
        'config': {
            'selectedMetrics': [],
            'selectedCharts': []
        }
    }


def default_template_data():
    """
    Return the configuration of the template a platform starts with: the
    """
    return {
        'config': {
            'selectedMetrics': [
                {'id': 'reports_received', 'title': 'Reports', 'chartType': 'number'}
            ],
            'selectedCharts': [
                {'id': 'returning_whistleblowers', 'title': 'Returning reporting persons', 'chartType': 'pie'},
                {'id': 'anonymity', 'title': 'Identity', 'chartType': 'pie'},
                {'id': 'tor', 'title': 'Tor', 'chartType': 'pie'},
                {'id': 'mobile', 'title': 'Mobile', 'chartType': 'pie'}
            ]
        }
    }


def db_load_default_statistical_template(session):
    """
    Transaction for loading the statistical template of the platform

    :param session: An ORM session
    """
    template = session.query(models.StatisticalReportTemplate) \
                      .filter(models.StatisticalReportTemplate.id == DEFAULT_TEMPLATE_ID) \
                      .one_or_none()

    if template is None:
        template = models.StatisticalReportTemplate({'id': DEFAULT_TEMPLATE_ID, 'tid': DEFAULT_PROFILE_ID})
        session.add(template)

    template.label = 'GlobaLeaks'
    template.data = default_template_data()


class FilterOptions(BaseHandler):
    check_roles = 'analyst'

    @inlineCallbacks
    def get(self):
        tid = self.request.tid
        channel_options = yield tw(get_channel_options, tid)
        return {'channel': channel_options}


def get_channel_options(session, tid):
    channels = session.query(models.Context.id, models.Context.name).filter(models.Context.tid == tid).order_by(models.Context.name).all()
    options = []
    for context_id, channel_name in channels:
        label = _context_display_label(channel_name)
        if label:
            options.append({'id': context_id, 'label': label})

    return options


class Statistics(BaseHandler):
    check_roles = 'analyst'

    def get(self):
        return get_stats(
            self.request.tid,
            None,
            self.request.language,
            self.session.user_id,
            self.session.cc
        )

    def post(self):
        filters = _parse_filters(self.request.content.read())
        return get_stats(
            self.request.tid,
            filters,
            self.request.language,
            self.session.user_id,
            self.session.cc
        )


def db_create_statistical_template(session, tid, request):
    request['id'] = uuid4()
    request['tid'] = tid
    request['data'] = request.get('data') or empty_template_data()

    template = models.StatisticalReportTemplate(request)
    session.add(template)
    session.flush()

    return template


def db_statistical_template_tids(session, tid):
    """
    Return the tenants holding the templates a site is presented with: the site

    :param session: An ORM session
    :param tid: A tenant ID
    :return: The tenant IDs the templates are looked up on
    """
    return {DEFAULT_PROFILE_ID, db_get_pid(session, tid) or DEFAULT_PROFILE_ID, tid}


def db_list_statistical_templates(session, tid):
    """
    Return the templates a site is presented with: the template of the platform

    :param session: An ORM session
    :param tid: A tenant ID
    :return: The templates of the site
    """
    templates = session.query(models.StatisticalReportTemplate) \
                       .filter(models.StatisticalReportTemplate.tid.in_(db_statistical_template_tids(session, tid))).all()

    return sorted(templates, key=lambda t: (t.id != DEFAULT_TEMPLATE_ID, t.label.lower()))


def db_get_statistical_template(session, tid, template_id):
    template = session.query(models.StatisticalReportTemplate) \
                      .filter(models.StatisticalReportTemplate.tid.in_(db_statistical_template_tids(session, tid)),
                              models.StatisticalReportTemplate.id == template_id).one_or_none()
    if not template:
        raise errors.ResourceNotFound

    return template


def db_get_own_statistical_template(session, tid, template_id):
    """
    Return a template of the site, the only kind a site writes: the template of

    :param session: An ORM session
    :param tid: A tenant ID
    :param template_id: The ID of the template
    :return: The template the site holds
    """
    template = db_get_statistical_template(session, tid, template_id)

    if template.tid != tid or template.id == DEFAULT_TEMPLATE_ID:
        raise errors.ForbiddenOperation

    return template


def db_get_default_statistical_template(session, tid, templates):
    """
    Return the ID of the template the statistics of a site are presented with:

    :param session: An ORM session
    :param tid: A tenant ID
    :param templates: The templates of the site
    :return: The ID of the template presenting the statistics
    """
    template_id = db_get_config_variable(session, tid, 'default_statistical_template')

    if not any(template.id == template_id for template in templates):
        template_id = DEFAULT_TEMPLATE_ID

    return template_id


def db_update_statistical_template(session, tid, template_id, request):
    template = db_get_own_statistical_template(session, tid, template_id)
    template.update(request)

    return template


def db_delete_statistical_template(session, tid, template_id):
    template = db_get_own_statistical_template(session, tid, template_id)

    # A template a report is built on is kept, or the report would lose its layout
    if session.query(models.StatisticalReport) \
              .filter(models.StatisticalReport.tid == tid,
                      models.StatisticalReport.template_id == template.id).first():
        raise errors.ForbiddenOperation

    session.delete(template)


def db_create_statistical_report(session, tid, request, language='en', user_id=None, user_cc=None):
    request['id'] = uuid4()
    request['tid'] = tid

    # A report is built on a template the site is presented with
    db_get_statistical_template(session, tid, request['template_id'])

    # A report is a frozen snapshot: the statistics are computed once, at
    # creation, and stored so that the view renders the stored values
    data = request.get('data') or {}
    data['snapshot'] = db_get_stats(session, tid, data.get('filters') or None, language, user_id, user_cc)
    request['data'] = data

    report = models.StatisticalReport(request)
    session.add(report)
    session.flush()
    return report


def db_list_statistical_reports(session, tid):
    return session.query(models.StatisticalReport).filter(models.StatisticalReport.tid == tid).all()


def db_get_statistical_report(session, tid, report_id):
    report = session.query(models.StatisticalReport).filter(models.StatisticalReport.tid == tid,
                                                           models.StatisticalReport.id == report_id).first()
    if not report:
        raise errors.ResourceNotFound
    return report


def db_update_statistical_report(session, tid, report_id, request):
    report = db_get_statistical_report(session, tid, report_id)
    report.update(request)
    return report


def db_delete_statistical_report(session, tid, report_id):
    report = db_get_statistical_report(session, tid, report_id)
    session.delete(report)


def serialize_statistical_template(template, tid, default_id):
    """
    Serialize a template of the statistics

    :param template: The template to be serialized
    :param tid: The tenant ID the template is presented to
    :param default_id: The ID of the template presenting the statistics
    :return: The serialization of the template
    """
    return {
        'id': template.id,
        'tid': template.tid,
        'label': template.label,
        'creation_date': template.creation_date,
        'editable': template.tid == tid and template.id != DEFAULT_TEMPLATE_ID,
        'default': template.id == default_id,
        'data': template.data if template.data is not None else empty_template_data()
    }


def serialize_statistical_report(report):
    return {
        'id': report.id,
        'tid': report.tid,
        'label': report.label,
        'creation_date': report.creation_date,
        'template_id': report.template_id,
        'data': report.data
    }


def create_statistical_template(session, tid, request):
    template = db_create_statistical_template(session, tid, request)
    return serialize_statistical_template(template, tid, db_get_config_variable(session, tid, 'default_statistical_template'))


def list_statistical_templates(session, tid):
    templates = db_list_statistical_templates(session, tid)
    default_id = db_get_default_statistical_template(session, tid, templates)
    return [serialize_statistical_template(t, tid, default_id) for t in templates]


def get_statistical_template(session, tid, template_id):
    template = db_get_statistical_template(session, tid, template_id)
    return serialize_statistical_template(template, tid, db_get_config_variable(session, tid, 'default_statistical_template'))


def update_statistical_template(session, tid, template_id, request):
    template = db_update_statistical_template(session, tid, template_id, request)
    return serialize_statistical_template(template, tid, db_get_config_variable(session, tid, 'default_statistical_template'))


def get_metric_catalog(session, tid, language='en'):
    return db_get_metric_catalog(session, tid, language)


def set_default_statistical_template(session, tid, template_id):
    """
    Configure the template the statistics of a site are presented with

    :param session: An ORM session
    :param tid: A tenant ID
    :param template_id: The ID of the template to be presented
    """
    db_get_statistical_template(session, tid, template_id)

    db_set_config_variable(session, tid, 'default_statistical_template', template_id)


def delete_statistical_template(session, tid, template_id):
    return db_delete_statistical_template(session, tid, template_id)


def create_statistical_report(session, tid, request, language='en', user_id=None, user_cc=None):
    report = db_create_statistical_report(session, tid, request, language, user_id, user_cc)
    return serialize_statistical_report(report)


def list_statistical_reports(session, tid):
    reports = db_list_statistical_reports(session, tid)
    return [serialize_statistical_report(r) for r in reports]


def get_statistical_report(session, tid, report_id):
    report = db_get_statistical_report(session, tid, report_id)
    return serialize_statistical_report(report)


def update_statistical_report(session, tid, report_id, request):
    report = db_update_statistical_report(session, tid, report_id, request)
    return serialize_statistical_report(report)


def delete_statistical_report(session, tid, report_id):
    return db_delete_statistical_report(session, tid, report_id)


class MetricCatalog(BaseHandler):
    # The catalog names the metrics and carries none of their values: it is read
    # by whoever is presented the templates, and says nothing about the reports
    check_roles = {'analyst', 'admin'}

    def get(self):
        return tw(get_metric_catalog, self.request.tid, self.request.language)


class StatisticalReportTemplates(BaseHandler):
    # Composed by the analysts and by the administrators holding the permission
    check_roles = {'analyst', 'admin'}

    require_permission = {'post': 'can_configure_statistical_report_templates'}

    def get(self):
        return tw(list_statistical_templates, self.request.tid)

    @inlineCallbacks
    def post(self):
        request = json.loads(self.request.content.read())
        request = yield self.validate_request(json.dumps(request), requests.AdminStatisticalTemplateDesc)
        res = yield tw(create_statistical_template, self.request.tid, request)
        return res


class StatisticalReportTemplateInstance(BaseHandler):
    check_roles = {'analyst', 'admin'}

    require_permission = {'put': 'can_configure_statistical_report_templates',
                          'delete': 'can_configure_statistical_report_templates'}

    def get(self, template_id):
        return tw(get_statistical_template, self.request.tid, template_id)

    @inlineCallbacks
    def put(self, template_id):
        request = json.loads(self.request.content.read())
        request = yield self.validate_request(json.dumps(request), requests.AdminStatisticalTemplateDesc)
        res = yield tw(update_statistical_template, self.request.tid, template_id, request)
        return res

    def delete(self, template_id):
        return tw(delete_statistical_template, self.request.tid, template_id)


class StatisticalReports(BaseHandler):
    check_roles = 'analyst'

    def get(self):
        return tw(list_statistical_reports, self.request.tid)

    @inlineCallbacks
    def post(self):
        request = json.loads(self.request.content.read())
        request = yield self.validate_request(json.dumps(request), requests.AdminStatisticalReportDesc)
        res = yield tw(create_statistical_report, self.request.tid, request,
                       self.request.language, self.session.user_id, self.session.cc)
        return res


class StatisticalReportInstance(BaseHandler):
    check_roles = 'analyst'

    def get(self, report_id):
        return tw(get_statistical_report, self.request.tid, report_id)

    @inlineCallbacks
    def put(self, report_id):
        request = json.loads(self.request.content.read())
        request = yield self.validate_request(json.dumps(request), requests.AdminStatisticalReportDesc)
        res = yield tw(update_statistical_report, self.request.tid, report_id, request)
        return res

    def delete(self, report_id):
        return tw(delete_statistical_report, self.request.tid, report_id)

