import hmac
import secrets
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import permission_required
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.core.cache import cache
from django.db import IntegrityError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_http_methods

from .forms import REPEAT_FIELDS, EmailLoginForm, LoginCodeForm, SectionFull, SubmissionForm, duplicate_message
from .models import ConferenceSettings, Document, FaqItem, LoginCode, NewsAttachment, NewsPost, Section, Submission

THANKS_SESSION_KEY = "conference_thanks"
FRESH_NEWS_DAYS = 7
HOME_NEWS = 3  # на главной — последние новости, остальные на /news/
NEWS_PER_PAGE = 10
REPEAT_SESSION_KEY = "conference_repeat"
# «Мои заявки»: после входа по почте и одноразовому коду доступ хранится в сессии ограниченное время.
MY_SESSION_KEY = "conference_my"
MY_PENDING_EMAIL_KEY = "conference_my_pending_email"
MY_SESSION_TTL = timedelta(hours=2)
LOGIN_CODE_TTL = timedelta(minutes=10)
LOGIN_CODE_MAX_ATTEMPTS = 5
# Не больше LOGIN_CODE_REQUEST_LIMIT писем с кодом за LOGIN_CODE_REQUEST_WINDOW секунд.
LOGIN_CODE_REQUEST_LIMIT = 5
LOGIN_CODE_REQUEST_WINDOW = 15 * 60

# kind в URL → (поле файла, поле исходного имени, подпись в имени скачанного файла)
SUBMISSION_FILES = {
    "work": ("file", "original_filename", None),
    "application": ("application_file", "application_original_filename", "заявка"),
    "consent": ("consent_file", "consent_original_filename", "согласие"),
}
BLANKS = {
    "application": ("application_pdf", "Заявка на участие — Эврика"),
    "application-word": ("application_template", "Заявка на участие — Эврика"),
    "consent": ("consent_pdf", "Согласие родителя — Эврика"),
    "consent-word": ("consent_template", "Согласие родителя — Эврика"),
    "requirements": ("requirements_template", "Требования к работе — Эврика"),
}
# Бланки в блоке «Документы» на главной: (вид, название, пояснение).
BLANK_LISTING = (
    ("application", "Заявка на участие", "Заполнить, подписать и приложить скан в анкете"),
    ("consent", "Согласие родителя (законного представителя)", "Подписывает родитель, скан прикладывается к анкете"),
    ("requirements", "Требования к работе", "Объём, структура и оформление работы"),
)


def _blank_items(conf):
    items = []
    for kind, title, description in BLANK_LISTING:
        files = []
        for label, link_kind in getattr(conf, f"{kind}_links"):
            file = getattr(conf, BLANKS[link_kind][0])
            if file.storage.exists(file.name):
                files.append({"label": label, "kind": link_kind, "size": file.size})
        if files:
            items.append({"title": title, "description": description, "files": files})
    return items


def home(request):
    sections = list(Section.objects.filter(is_active=True))
    for section in sections:
        section.free_total = sum(section.free_places().values())
    news = list(NewsPost.visible()[: HOME_NEWS + 1])
    context = {
        "sections": sections,
        "news": news[:HOME_NEWS],
        "more_news": len(news) > HOME_NEWS,
        # Свежая новость (до FRESH_NEWS_DAYS дней) дублируется плашкой под первым экраном.
        "fresh_news": news[0] if news and news[0].published_at >= timezone.now() - timedelta(days=FRESH_NEWS_DAYS) else None,
        "documents": Document.objects.filter(is_published=True),
        "faq": FaqItem.objects.filter(is_published=True),
        "blanks": _blank_items(ConferenceSettings.load()),
    }
    return render(request, "conference/home.html", context)


@require_http_methods(["GET", "POST"])
def submit(request):
    if not ConferenceSettings.load().is_submission_open:
        return render(request, "conference/submit.html", {"closed": True})

    # «Подать ещё одну работу»: школа и руководитель подставляются из прошлой заявки.
    initial = request.session.get(REPEAT_SESSION_KEY, {}) if "more" in request.GET else {}
    form = SubmissionForm(request.POST or None, request.FILES or None, initial=initial)
    # Переход из карточки секции на главной: секция уже выбрана, если в ней есть места.
    if request.method == "GET" and request.GET.get("section", "").isdigit():
        section_id = int(request.GET["section"])
        for value, (free, section, _number) in form.slots.items():
            if section.pk == section_id and free:
                form.initial["section_slot"] = value
    if request.method == "POST" and form.is_valid():
        if form.is_spam:
            return redirect("conference:thanks")
        try:
            submission = form.save()
        except IntegrityError:
            # Две одинаковые анкеты отправили одновременно — вторую не пропустило ограничение в базе.
            form.add_error("section_slot", duplicate_message(form.instance.section))
            return render(request, "conference/submit.html", {"form": form})
        except SectionFull:
            # Пересчитываем свободные места: проверка формы сама отметит занятую секцию.
            form = SubmissionForm(request.POST, request.FILES)
            if form.is_valid() or "section_slot" not in form.errors:
                form.add_error("section_slot", "Пока вы заполняли анкету, эту секцию заняли. Выберите другую.")
            return render(request, "conference/submit.html", {"form": form})
        request.session[THANKS_SESSION_KEY] = {
            "number": submission.number,
            "email": submission.email,
        }
        request.session[REPEAT_SESSION_KEY] = {name: form.cleaned_data[name] for name in REPEAT_FIELDS}
        # Почту заранее подставим в форму входа, но доступ к заявкам даёт только код из письма.
        request.session[MY_PENDING_EMAIL_KEY] = submission.email.lower()
        return redirect("conference:thanks")
    return render(request, "conference/submit.html", {"form": form, "repeat": bool(initial)})


def thanks(request):
    # Не удаляем из сессии, чтобы номер не пропадал при обновлении страницы.
    return render(request, "conference/thanks.html", {"application": request.session.get(THANKS_SESSION_KEY)})


def privacy(request):
    return render(request, "conference/privacy.html")


def blank(request, kind):
    """Пустой бланк документа — открыт всем, его скачивают участники."""
    if kind not in BLANKS:
        raise Http404
    field_name, title = BLANKS[kind]
    file = getattr(ConferenceSettings.load(), field_name)
    if not file or not file.storage.exists(file.name):
        raise Http404("Бланк не загружен")
    return FileResponse(file.open("rb"), as_attachment=True, filename=f"{title}{Path(file.name).suffix}")


@staff_member_required
@permission_required("conference.view_submission", raise_exception=True)
def download_submission(request, pk, kind="work"):
    if kind not in SUBMISSION_FILES:
        raise Http404
    file_field, original_field, label = SUBMISSION_FILES[kind]
    submission = get_object_or_404(Submission, pk=pk)
    file = getattr(submission, file_field)
    if not file or not file.storage.exists(file.name):
        raise Http404("Файл не найден")
    original = getattr(submission, original_field) or file.name
    if label:
        filename = f"{submission.pk:04d}_{submission.last_name}_{label}{Path(original).suffix.lower()}"
    else:
        filename = f"{submission.pk:04d}_{submission.last_name}_{original}"
    return FileResponse(file.open("rb"), as_attachment=True, filename=filename)


def _news_or_404(request, pk):
    """Опубликованная новость — всем; черновик или запланированная — только оргкомитету."""
    post = get_object_or_404(NewsPost, pk=pk)
    if not post.is_visible and not request.user.has_perm("conference.view_newspost"):
        raise Http404
    return post


def news_detail(request, pk):
    post = _news_or_404(request, pk)
    return render(request, "conference/news.html", {"post": post, "attachments": post.attachments.all()})


def news_cover(request, pk):
    post = _news_or_404(request, pk)
    if not post.cover or not post.cover.storage.exists(post.cover.name):
        raise Http404("Картинка не найдена")
    response = FileResponse(post.cover.open("rb"), content_type="image/jpeg")
    response["Cache-Control"] = "public, max-age=86400" if post.is_visible else "private, no-store"
    return response


def news_file(request, pk):
    attachment = get_object_or_404(NewsAttachment.objects.select_related("news"), pk=pk)
    _news_or_404(request, attachment.news_id)
    if not attachment.file.storage.exists(attachment.file.name):
        raise Http404("Файл не найден")
    filename = f"{attachment.title}{Path(attachment.file.name).suffix}"
    return FileResponse(attachment.file.open("rb"), as_attachment=True, filename=filename)


def news_list(request):
    page = Paginator(NewsPost.visible(), NEWS_PER_PAGE).get_page(request.GET.get("page"))
    return render(request, "conference/news_list.html", {"page_obj": page if page.paginator.count else None})


def documents_redirect(request):
    return redirect(reverse("conference:home") + "#documents")


def download_document(request, pk):
    """Опубликованные документы открыты всем; файлы не раздаются через MEDIA_URL напрямую."""
    document = get_object_or_404(Document, pk=pk)
    # Скрытый документ может скачать только оргкомитет — например, чтобы проверить файл перед публикацией.
    if not document.is_published and not request.user.has_perm("conference.view_document"):
        raise Http404
    if not document.file or not document.file.storage.exists(document.file.name):
        raise Http404("Файл не найден")
    filename = f"{document.title}{Path(document.file.name).suffix}"
    return FileResponse(document.file.open("rb"), as_attachment=True, filename=filename)


# --- «Мои заявки»: просмотр и редактирование своих заявок по почте и одноразовому коду ---


def _login_code_hash(email, code):
    return salted_hmac("conference.login-code", f"{email.lower()}:{code}", algorithm="sha256").hexdigest()


def _remember_participant(request, email):
    request.session[MY_SESSION_KEY] = {"email": email.lower(), "at": timezone.now().isoformat()}


def _participant(request):
    """Почта вошедшего участника или None, если вход не выполнен или устарел."""
    data = request.session.get(MY_SESSION_KEY)
    if not isinstance(data, dict):
        return None
    try:
        at = datetime.fromisoformat(data["at"])
    except (KeyError, TypeError, ValueError):
        return None
    if timezone.now() - at > MY_SESSION_TTL:
        request.session.pop(MY_SESSION_KEY, None)
        return None
    email = data.get("email")
    return email.lower() if isinstance(email, str) and email else None


def _my_submissions(email):
    return Submission.objects.filter(email__iexact=email).select_related("section")


def _login_code_request_keys(request, email):
    ip = request.META.get("REMOTE_ADDR", "unknown")
    return [f"my-code:ip:{ip}", f"my-code:email:{email}"]


def _send_login_code(email):
    code = f"{secrets.randbelow(1_000_000):06d}"
    LoginCode.objects.filter(email__iexact=email).delete()
    LoginCode.objects.create(
        email=email, code_hash=_login_code_hash(email, code),
        expires_at=timezone.now() + LOGIN_CODE_TTL,
    )
    minutes = int(LOGIN_CODE_TTL.total_seconds() // 60)
    try:
        send_mail(
            "Код для входа в «Мои заявки»",
            f"Здравствуйте!\n\nКод для входа в раздел «Мои заявки»: {code}\n\n"
            f"Код действует {minutes} минут. Если вы его не запрашивали, просто проигнорируйте письмо.\n",
            None, [email], fail_silently=False,
        )
    except Exception:
        LoginCode.objects.filter(email__iexact=email).delete()
        raise


@require_http_methods(["GET", "POST"])
def my(request):
    participant = _participant(request)
    if participant and request.method == "GET":
        return render(request, "conference/my.html", {"submissions": _my_submissions(participant)})

    initial = {"email": request.session.get(MY_PENDING_EMAIL_KEY, "")} if request.method == "GET" else None
    form = EmailLoginForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"]
        keys = _login_code_request_keys(request, email)
        if any(cache.get(key, 0) >= LOGIN_CODE_REQUEST_LIMIT for key in keys):
            form.add_error(None, "Слишком много запросов кода. Подождите 15 минут и попробуйте снова.")
        elif not settings.MAIL_CONFIGURED:
            form.add_error(None, "Отправка писем на сайте ещё не настроена. Напишите оргкомитету.")
        else:
            for key in keys:
                cache.add(key, 0, LOGIN_CODE_REQUEST_WINDOW)
                cache.incr(key)
            if _my_submissions(email).exists():
                try:
                    _send_login_code(email)
                except Exception:
                    form.add_error(None, "Не удалось отправить письмо с кодом. Попробуйте ещё раз чуть позже.")
                else:
                    request.session[MY_PENDING_EMAIL_KEY] = email
                    return redirect("conference:my_code")
            else:
                # Ответ одинаковый для существующей и несуществующей почты, чтобы не раскрывать адреса.
                request.session[MY_PENDING_EMAIL_KEY] = email
                return redirect("conference:my_code")
    return render(request, "conference/my.html", {"form": form})


@require_http_methods(["GET", "POST"])
def my_code(request):
    email = request.session.get(MY_PENDING_EMAIL_KEY)
    if not email:
        return redirect("conference:my")
    form = LoginCodeForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        now = timezone.now()
        entry = LoginCode.objects.filter(email__iexact=email).order_by("-created_at").first()
        if not entry or entry.expires_at <= now or entry.attempts >= LOGIN_CODE_MAX_ATTEMPTS:
            form.add_error(None, "Код недействителен или истёк. Запросите новый код.")
        elif hmac.compare_digest(entry.code_hash, _login_code_hash(email, form.cleaned_data["code"])):
            entry.delete()
            request.session.pop(MY_PENDING_EMAIL_KEY, None)
            request.session.cycle_key()
            _remember_participant(request, email)
            return redirect("conference:my")
        else:
            entry.attempts += 1
            entry.save(update_fields=["attempts"])
            if entry.attempts >= LOGIN_CODE_MAX_ATTEMPTS:
                form.add_error(None, "Слишком много неверных попыток. Запросите новый код.")
            else:
                form.add_error(None, "Неверный код. Проверьте письмо.")
    return render(request, "conference/my_code.html", {"form": form, "email": email})


@require_http_methods(["POST"])
def my_logout(request):
    request.session.pop(MY_SESSION_KEY, None)
    request.session.pop(MY_PENDING_EMAIL_KEY, None)
    return redirect("conference:my")


@require_http_methods(["GET", "POST"])
def my_edit(request, pk):
    participant = _participant(request)
    if not participant:
        return redirect("conference:my")
    submission = get_object_or_404(_my_submissions(participant), pk=pk)
    if not submission.is_editable:
        messages.info(request, f"Заявку {submission.number} изменить уже нельзя.")
        return redirect("conference:my")

    form = SubmissionForm(request.POST or None, request.FILES or None, instance=submission)
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except IntegrityError:
            form.add_error("section_slot", duplicate_message(form.instance.section))
        except SectionFull:
            form = SubmissionForm(request.POST, request.FILES, instance=Submission.objects.get(pk=pk))
            if form.is_valid() or "section_slot" not in form.errors:
                form.add_error("section_slot", "Пока вы редактировали заявку, эту секцию заняли. Выберите другую.")
        else:
            new_email = form.instance.email.lower()
            if new_email != participant:
                # Смена почты не должна открывать заявки другого человека с этой почтой.
                request.session.pop(MY_SESSION_KEY, None)
                request.session[MY_PENDING_EMAIL_KEY] = new_email
                messages.success(
                    request,
                    f"Изменения в заявке {form.instance.number} сохранены. Почта изменена — войдите снова с новым адресом.",
                )
            else:
                _remember_participant(request, new_email)
                messages.success(request, f"Изменения в заявке {form.instance.number} сохранены.")
            return redirect("conference:my")
    return render(request, "conference/submit.html", {"form": form, "editing": submission})


@require_http_methods(["GET", "POST"])
def my_delete(request, pk):
    participant = _participant(request)
    if not participant:
        return redirect("conference:my")
    submission = get_object_or_404(_my_submissions(participant), pk=pk)
    if not submission.is_editable:
        messages.info(request, f"Заявку {submission.number} удалить уже нельзя: приём работ закрыт.")
        return redirect("conference:my")
    if request.method == "POST":
        number = submission.number
        submission.delete()  # файлы удаляет сигнал post_delete
        messages.success(request, f"Заявка {number} удалена.")
        if not _my_submissions(participant).exists():
            # Заявок больше нет — показывать нечего, участник снова увидит форму входа.
            request.session.pop(MY_SESSION_KEY, None)
        return redirect("conference:my")
    return render(request, "conference/my_delete.html", {"submission": submission})
