import io
import shutil
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from smtplib import SMTPServerDisconnected
from unittest.mock import patch
from urllib.parse import quote

from django.conf import settings
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Group, Permission
from django.contrib.messages import get_messages
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.mail import EmailMessage
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.forms.models import model_to_dict
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone, translation
from django.utils.datastructures import MultiValueDict
from django.utils.http import urlencode
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

from members.models import Member

from .admin import (
    ExpenseClaimAdmin,
    ExpenseClaimAdminForm,
    ExpenseReceiptInline,
    ExpenseSignatureAdmin,
    ExpenseSignatureForm,
)
from .forms import (
    FORM_PAGE_BYTES,
    IMAGE_PDF_BYTES,
    MAX_DESCRIPTION_LENGTH,
    MAX_MAILED_PDF_BYTES,
    MAX_RECEIPTS,
    ExpenseClaimForm,
    mailed_pdf_bytes,
)
from .models import MAX_RECEIPT_BYTES, ExpenseClaim, ExpenseReceipt, ExpenseSignature
from .pdf_state import render_state, state_digest
from .tasks import (
    BODY_SIZE,
    BOLD_FONT,
    CONTENT_WIDTH,
    HEADER_GAP,
    LABEL_X,
    LOGO_WIDTH,
    MARGIN,
    MAX_RECEIPT_JPEG_BYTES,
    NAME_MIN_SIZE,
    NAME_SIZE,
    PAGE_HEIGHT,
    PAGE_WIDTH,
    SIGNATURE_HEIGHT,
    VALUE_WIDTH,
    VALUE_X,
    _build_document,
    _draw_label,
    _header_layout,
    _logo_geometry,
    _logo_path,
    _print_jpeg,
    _receipt_image,
    _store_pdf,
    _wrap,
    build_signature_preview,
    generate_expense_pdf,
    notify_board_of_claim,
)
from .views import _enqueue

IMAGE_FORMATS = {
    'jpg': 'JPEG',
    'jpeg': 'JPEG',
    'png': 'PNG',
    'gif': 'GIF',
    'webp': 'WEBP',
}


def image_bytes(image_format='PNG', size=(10, 10)):
    buffer = io.BytesIO()
    Image.new('RGB', size, 'white').save(buffer, image_format)
    return buffer.getvalue()


def noise_png(size):
    """A picture with no pattern for JPEG to compress: the worst case for its size."""
    buffer = io.BytesIO()
    Image.merge('RGB', [Image.effect_noise(size, 90) for _ in range(3)]).save(buffer, 'PNG')
    return buffer.getvalue()


def pdf_bytes():
    buffer = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    writer.write(buffer)
    return buffer.getvalue()


def text_pdf_bytes(pages=('Digitalt kvitto',)):
    """A PDF with readable text, standing in for a shop's digital receipt."""
    buffer = io.BytesIO()
    canvas_ = canvas.Canvas(buffer, pagesize=A4)
    for line in pages:
        canvas_.setFont('Helvetica', 18)
        canvas_.drawString(72, 700, line)
        canvas_.showPage()
    canvas_.save()
    return buffer.getvalue()


def png_upload(name='kvitto.png'):
    return SimpleUploadedFile(name, image_bytes('PNG'), content_type='image/png')


def pdf_upload(name='kvitto.pdf'):
    return SimpleUploadedFile(name, pdf_bytes(), content_type='application/pdf')


def junk_upload(name='kvitto.jpg', content=b'inte en bild'):
    return SimpleUploadedFile(name, content, content_type='image/jpeg')


def claim_payload(**overrides):
    payload = {
        'recipient_name': 'Eva Testare',
        'description': 'Tågbiljett till styrelsemöte',
        'amount': '25.50',
        'payment_method': ExpenseClaim.PAYMENT_CASH,
        'bank_account': '',
    }
    payload.update(overrides)
    return payload


def claim_form(files=(), **overrides):
    return ExpenseClaimForm(data=claim_payload(**overrides), files=MultiValueDict({'receipts': list(files)}))


def make_member(username, **overrides):
    return Member.objects.create_user(username=username, password='pwd', email=f'{username}@example.com', **overrides)


def give_treasurer_role(member):
    """Put a member in the treasurer's role, which only opens the gate here.

    Outside these tests the role carries every expense permission; emptied, a
    test's own permission list decides what its user may do, as before the role.
    Each test's transaction restores the role's permissions.
    """
    role = Group.objects.get(name=settings.EXPENSES_TREASURER_GROUP)
    role.permissions.clear()
    member.groups.add(role)


def make_staff_member(username, permissions=()):
    """A staff member; one given expense permissions also holds the treasurer's role,
    without which those permissions grant nothing (expenses/auth.py)."""
    group, _created = Group.objects.get_or_create(name=settings.STAFF_GROUPS[0])
    member = make_member(username)
    member.groups.add(group)
    if permissions:
        give_treasurer_role(member)
    for codename in permissions:
        member.user_permissions.add(Permission.objects.get(content_type__app_label='expenses', codename=codename))
    return member


def make_claim(member, **overrides):
    fields = {
        'recipient_name': 'Eva Testare',
        'description': 'Tågbiljett till styrelsemöte',
        'amount': Decimal('25.50'),
        'payment_method': ExpenseClaim.PAYMENT_CASH,
        'bank_account': '',
    }
    fields.update(overrides)
    return ExpenseClaim.objects.create(submitted_by=member, **fields)


def make_receipt(claim, name='kvitto.png', content=None):
    upload = SimpleUploadedFile(name, content if content is not None else image_bytes('PNG'))
    return ExpenseReceipt.objects.create(claim=claim, file=upload)


def signature_bytes(size=(240, 90)):
    """A transparent PNG, the shape a scanned signature usually has."""
    buffer = io.BytesIO()
    Image.new('RGBA', size, (0, 0, 0, 0)).save(buffer, 'PNG')
    return buffer.getvalue()


def signature_upload(name='signatur.png', content=None):
    return SimpleUploadedFile(name, signature_bytes() if content is None else content, content_type='image/png')


def make_signature(name='Eva Skattmästare', active=False, content=None):
    return ExpenseSignature.objects.create(
        name=name,
        image=signature_upload(content=content),
        is_active=active,
    )


def page_images_of_size(pdf, size, page=0):
    """The images a page draws that have exactly this pixel size.

    The association mark is an image on the claim page too, so a test that
    counts images has to say which one it means.
    """
    images = PdfReader(io.BytesIO(pdf)).pages[page].images
    return [image for image in images if image.image.size == size]


def exif_jpeg_bytes(size=(80, 40), orientation=6):
    """A JPEG carrying an EXIF orientation tag, the way a phone stores a photo."""
    buffer = io.BytesIO()
    exif = Image.Exif()
    exif[0x0112] = orientation
    Image.new('RGB', size, 'white').save(buffer, 'JPEG', exif=exif.tobytes())
    return buffer.getvalue()


def text_positions(pdf):
    """The (text, x, y, font size) of every text run drawn in the PDF."""
    positions = []
    for page in PdfReader(io.BytesIO(pdf)).pages:

        def visitor(text, cm, tm, font_dict, font_size):
            if text.strip():
                positions.append((text.strip(), tm[4], tm[5], font_size))

        page.extract_text(visitor_text=visitor)

    return positions


def stored_pdfs(storage, year):
    """The PDF object names under a year, empty when nothing was stored yet."""
    try:
        return set(storage.listdir(f'expenses/pdfs/{year}')[1])
    except FileNotFoundError:
        return set()


def mark_pdf_current(claim):
    """Give a hand-saved PDF the fingerprint the worker would have written."""
    claim.pdf_source_state = state_digest(render_state(claim))
    claim.save(update_fields=['pdf_source_state'])
    return claim


def truncated_jpeg_bytes(size=(240, 160)):
    """A JPEG that verify() accepts but Pillow cannot decode.

    A member can upload one of these: the form's content check only verifies the
    header, and the worker is where the pixels are really read.
    """
    buffer = io.BytesIO()
    Image.new('RGB', size, 'white').save(buffer, 'JPEG')
    data = buffer.getvalue()
    for cut in range(50, 90):
        candidate = data[: len(data) * cut // 100]
        try:
            with Image.open(io.BytesIO(candidate)) as image:
                image.verify()
        except Exception:
            continue
        try:
            with Image.open(io.BytesIO(candidate)) as image:
                image.load()
        except Exception:
            return candidate
    raise AssertionError('no truncated JPEG candidate')


class TemporaryMediaMixin:
    """Give every test class its own MEDIA_ROOT so uploads never touch media/."""

    @classmethod
    def setUpClass(cls):
        cls._media_root = tempfile.mkdtemp()
        cls._media_override = override_settings(MEDIA_ROOT=cls._media_root)
        cls._media_override.enable()
        try:
            super().setUpClass()
        except Exception:
            # setUpClass failing means tearDownClass never runs, so the override
            # and the temporary directory have to be undone here.
            cls._media_override.disable()
            shutil.rmtree(cls._media_root, ignore_errors=True)
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            super().tearDownClass()
        finally:
            cls._media_override.disable()
            shutil.rmtree(cls._media_root, ignore_errors=True)


class TemporaryMediaMixinTests(SimpleTestCase):
    def test_a_failing_setup_does_not_leak_the_media_root_override(self):
        original = settings.MEDIA_ROOT

        class BrokenSetup:
            @classmethod
            def setUpClass(cls):
                raise RuntimeError('setup failed')

        class FailingTest(TemporaryMediaMixin, BrokenSetup, SimpleTestCase):
            pass

        with self.assertRaises(RuntimeError):
            FailingTest.setUpClass()

        self.assertEqual(settings.MEDIA_ROOT, original)
        self.assertFalse(Path(FailingTest._media_root).exists())


class ExpenseUrlTests(SimpleTestCase):
    def test_list_url_is_mounted_under_expenses(self):
        self.assertEqual(reverse('expenses:list'), '/expenses/')


class ExpenseClaimHelperTests(SimpleTestCase):
    def test_get_absolute_url_points_at_the_claim_detail_page(self):
        self.assertEqual(ExpenseClaim(pk=7).get_absolute_url(), reverse('expenses:detail', args=[7]))

    def test_pdf_filename_uses_the_claim_pk(self):
        self.assertEqual(ExpenseClaim(pk=7).pdf_filename, 'kostnadsersattning-7.pdf')

    def test_is_reviewed_follows_the_status(self):
        expected = {
            ExpenseClaim.STATUS_PENDING: False,
            ExpenseClaim.STATUS_APPROVED: True,
            ExpenseClaim.STATUS_REJECTED: True,
        }
        for status, is_reviewed in expected.items():
            with self.subTest(status=status):
                self.assertEqual(ExpenseClaim(status=status).is_reviewed, is_reviewed)


class ExpenseClaimCleanTests(SimpleTestCase):
    """The IBAN rule lives in clean(), which both the site form and the admin
    change form run through model validation - see docs/dev/expenses.md."""

    @staticmethod
    def claim(**overrides):
        fields = {
            'recipient_name': 'Eva Testare',
            'description': 'Tågbiljett',
            'amount': Decimal('25.50'),
            'payment_method': ExpenseClaim.PAYMENT_CASH,
            'bank_account': '',
        }
        fields.update(overrides)
        return ExpenseClaim(**fields)

    def test_bank_claim_stores_the_formatted_iban(self):
        claim = self.claim(payment_method=ExpenseClaim.PAYMENT_BANK, bank_account='FI2112345600000785')

        claim.clean()

        self.assertEqual(claim.bank_account, 'FI21 1234 5600 0007 85')

    def test_bank_claim_requires_an_iban(self):
        claim = self.claim(payment_method=ExpenseClaim.PAYMENT_BANK, bank_account=' ')

        with self.assertRaises(ValidationError) as caught:
            claim.clean()

        self.assertIn('bank_account', caught.exception.message_dict)

    def test_bank_claim_rejects_an_invalid_iban(self):
        claim = self.claim(payment_method=ExpenseClaim.PAYMENT_BANK, bank_account='FI0012345600000785')

        with self.assertRaises(ValidationError) as caught:
            claim.clean()

        self.assertIn('bank_account', caught.exception.message_dict)

    def test_cash_claim_clears_the_bank_account(self):
        claim = self.claim(bank_account='FI2112345600000785')

        claim.clean()

        self.assertEqual(claim.bank_account, '')

    def test_a_signed_claim_cannot_leave_the_approved_status(self):
        claim = self.claim(status=ExpenseClaim.STATUS_REJECTED)
        claim.signature = ExpenseSignature(pk=1)

        with self.assertRaises(ValidationError) as caught:
            claim.clean()

        self.assertIn('Ta bort signaturen innan status ändras.', caught.exception.messages)

    def test_a_signed_approved_claim_passes_clean(self):
        claim = self.claim(status=ExpenseClaim.STATUS_APPROVED)
        claim.signature = ExpenseSignature(pk=1)

        claim.clean()

    def test_str_shows_the_amount_with_the_locale_decimal_separator(self):
        claim = self.claim(amount=Decimal('25.50'))

        self.assertEqual(str(claim), 'Eva Testare, 25,50 EUR')


class ExpenseClaimDatabaseRuleTests(TestCase):
    """The validators are backed by database constraints, so a write that skips
    clean() is still refused."""

    @classmethod
    def setUpTestData(cls):
        cls.member = make_member('constraint-member')

    def test_full_clean_rejects_an_amount_below_one_cent(self):
        claim = ExpenseClaim(
            recipient_name='Eva Testare',
            description='Tågbiljett',
            amount=Decimal('0.00'),
            payment_method=ExpenseClaim.PAYMENT_CASH,
            submitted_by=self.member,
        )

        with self.assertRaises(ValidationError) as caught:
            claim.full_clean()

        self.assertIn('amount', caught.exception.message_dict)

    def test_amount_constraint_rejects_zero(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_claim(self.member, amount=Decimal('0.00'))

    def test_bank_account_constraint_rejects_a_blank_iban(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_claim(self.member, payment_method=ExpenseClaim.PAYMENT_BANK, bank_account='')


class ExpenseClaimRelationTests(TestCase):
    def test_deleting_the_submitter_deletes_their_claims(self):
        member = make_member('cascade-member')
        claim = make_claim(member)

        member.delete()

        self.assertFalse(ExpenseClaim.objects.filter(pk=claim.pk).exists())

    def test_deleting_the_reviewer_keeps_the_decision_and_the_claim(self):
        owner = make_member('reviewed-owner')
        reviewer = make_member('reviewed-reviewer')
        claim = make_claim(owner, status=ExpenseClaim.STATUS_APPROVED, reviewed_by=reviewer)

        reviewer.delete()

        claim.refresh_from_db()
        self.assertEqual(claim.status, ExpenseClaim.STATUS_APPROVED)
        self.assertIsNone(claim.reviewed_by)


class ExpenseReceiptStorageTests(TemporaryMediaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = make_member('storage-member')
        cls.claim = make_claim(cls.member)

    def test_receipt_is_stored_under_a_random_name_with_the_extension_kept(self):
        receipt = make_receipt(self.claim, name='Mitt Kvitto.JPG')

        path = Path(receipt.file.name)

        self.assertEqual(path.parent, Path(f'expenses/receipts/{timezone.localdate().year}'))
        self.assertEqual(path.suffix, '.jpg')
        self.assertRegex(path.stem, r'^[0-9a-f]{32}$')
        self.assertNotIn('kvitto', path.stem)

    def test_two_receipts_get_different_storage_names(self):
        first = make_receipt(self.claim, name='samma.png')
        second = make_receipt(self.claim, name='samma.png')

        self.assertNotEqual(first.file.name, second.file.name)

    def test_unknown_extension_is_dropped_from_the_storage_name(self):
        receipt = make_receipt(self.claim, name='anteckningar.txt', content=b'inte ett kvitto')

        path = Path(receipt.file.name)

        self.assertEqual(path.parent, Path(f'expenses/receipts/{timezone.localdate().year}'))
        self.assertEqual(path.suffix, '')
        self.assertRegex(path.name, r'^[0-9a-f]{32}$')

    def test_is_pdf_tracks_the_file_extension(self):
        pdf_receipt = make_receipt(self.claim, name='kvitto.pdf', content=pdf_bytes())
        image_receipt = make_receipt(self.claim, name='kvitto.png')

        self.assertTrue(pdf_receipt.is_pdf)
        self.assertFalse(image_receipt.is_pdf)

    def test_generated_pdf_is_stored_under_the_pdf_directory(self):
        claim = make_claim(self.member, recipient_name='PDF-mottagare')

        claim.pdf.save(f'kostnadsersattning-{claim.pk}.pdf', ContentFile(pdf_bytes()), save=True)

        path = Path(claim.pdf.name)
        self.assertEqual(path.parent, Path(f'expenses/pdfs/{timezone.localdate(claim.submitted_at).year}'))
        self.assertEqual(path.suffix, '.pdf')
        self.assertRegex(path.stem, r'^[0-9a-f]{32}$')

    def test_deleting_the_claim_deletes_the_stored_receipt_files(self):
        claim = make_claim(self.member, recipient_name='Raderas')
        receipt = make_receipt(claim)
        stored_path = Path(settings.MEDIA_ROOT, receipt.file.name)
        self.assertTrue(stored_path.exists())

        # django-cleanup deletes files after the transaction commits, which the
        # test transaction never does on its own.
        with self.captureOnCommitCallbacks(execute=True):
            claim.delete()

        self.assertFalse(stored_path.exists())
        self.assertFalse(ExpenseReceipt.objects.filter(pk=receipt.pk).exists())


class ExpenseClaimFormTests(TestCase):
    def test_accepts_every_allowed_image_extension_and_pdf(self):
        files = [
            SimpleUploadedFile(f'kvitto.{extension}', image_bytes(image_format), content_type='image/jpeg')
            for extension, image_format in IMAGE_FORMATS.items()
        ]
        files.append(pdf_upload())

        form = claim_form(files)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(len(form.cleaned_data['receipts']), len(IMAGE_FORMATS) + 1)

    def test_rejects_an_unlisted_extension(self):
        form = claim_form([junk_upload('kvitto.txt', content=image_bytes('PNG'))])

        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors.as_data()['receipts'][0].code, 'unsupported')

    def test_rejects_a_jpg_that_is_not_an_image(self):
        form = claim_form([junk_upload('kvitto.jpg')])

        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors.as_data()['receipts'][0].code, 'invalid')

    def test_rejects_a_pdf_that_is_not_a_pdf(self):
        form = claim_form([junk_upload('kvitto.pdf', content=b'inte en pdf')])

        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors.as_data()['receipts'][0].code, 'invalid')

    def test_ignores_the_browser_supplied_content_type(self):
        upload = SimpleUploadedFile('kvitto.png', image_bytes('PNG'), content_type='application/octet-stream')

        form = claim_form([upload])

        self.assertTrue(form.is_valid(), form.errors)

    def test_rejects_more_than_the_maximum_number_of_receipts(self):
        form = claim_form([png_upload(f'kvitto-{index}.png') for index in range(MAX_RECEIPTS + 1)])

        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors.as_data()['receipts'][0].code, 'too_many')

    def test_rejects_a_receipt_over_the_per_file_limit(self):
        upload = SimpleUploadedFile('stort.jpg', b'x' * (MAX_RECEIPT_BYTES + 1))

        form = claim_form([upload])

        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors.as_data()['receipts'][0].code, 'too_large')

    def test_rejects_receipts_over_the_total_limit(self):
        # Four 8 MB files are each under the per-file cap and together over the
        # 30 MB cap. Trailing zero bytes are ignored by Pillow's verify().
        padded_png = image_bytes('PNG') + b'\0' * (8 * 1024 * 1024)
        files = [SimpleUploadedFile(f'kvitto-{index}.png', padded_png) for index in range(4)]

        form = claim_form(files)

        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors.as_data()['receipts'][0].code, 'too_large_total')

    def test_ten_pictures_always_fit_in_the_board_mail(self):
        self.assertLessEqual(FORM_PAGE_BYTES + MAX_RECEIPTS * IMAGE_PDF_BYTES, MAX_MAILED_PDF_BYTES)

    def test_pdf_receipts_too_large_to_mail_are_refused(self):
        with patch('expenses.forms.MAX_MAILED_PDF_BYTES', FORM_PAGE_BYTES + 100):
            form = claim_form([pdf_upload()])

            self.assertFalse(form.is_valid())
        self.assertEqual(form.errors.as_data()['receipts'][0].code, 'too_large_to_mail')

    def test_the_description_is_capped(self):
        form = ExpenseClaimForm(
            data=claim_payload(description='x' * (MAX_DESCRIPTION_LENGTH + 1)), files={'receipts': [png_upload()]}
        )

        self.assertFalse(form.is_valid())
        self.assertIn('description', form.errors)
        self.assertEqual(form['description'].field.widget.attrs['maxlength'], str(MAX_DESCRIPTION_LENGTH))

    def test_a_line_break_counts_once_like_in_the_browser(self):
        # The textarea counts a line break as one character, the browser sends CRLF.
        description = ('x' * 99 + '\r\n') * (MAX_DESCRIPTION_LENGTH // 100)

        form = ExpenseClaimForm(data=claim_payload(description=description), files={'receipts': [png_upload()]})

        self.assertTrue(form.is_valid(), form.errors)

    def test_requires_at_least_one_receipt(self):
        form = claim_form()

        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors.as_data()['receipts'][0].code, 'required')

    def test_renders_a_multi_file_input(self):
        html = str(ExpenseClaimForm()['receipts'])

        self.assertIn('type="file"', html)
        self.assertIn('multiple', html)

    def test_the_payment_method_starts_with_a_swedish_prompt(self):
        choices = dict(ExpenseClaimForm().fields['payment_method'].choices)

        self.assertEqual(choices[''], 'Välj betalningsmetod')
        self.assertEqual(choices[ExpenseClaim.PAYMENT_BANK], 'Banköverföring')

    def test_a_rejected_field_is_marked_invalid_for_assistive_technology(self):
        form = claim_form(recipient_name='')
        self.assertFalse(form.is_valid())

        html = str(form['recipient_name'])

        self.assertIn('aria-invalid="true"', html)

    def test_a_model_validation_error_marks_its_control_invalid_too(self):
        # The IBAN is checked by ExpenseClaim.clean(), so the error reaches the
        # form as one model error carrying a field dict, not as a field error.
        form = claim_form(
            [png_upload()],
            payment_method=ExpenseClaim.PAYMENT_BANK,
            bank_account='FI00 0000',
        )

        self.assertFalse(form.is_valid())
        self.assertIn('bank_account', form.errors)
        # Django's BoundField marks any errored control when it renders, so the
        # rendered markup alone would pass without the form doing anything. The
        # widget attribute is what this form sets itself.
        self.assertEqual(form.fields['bank_account'].widget.attrs.get('aria-invalid'), 'true')
        self.assertIn('aria-invalid="true"', str(form['bank_account']))

    def test_each_control_describes_itself_with_the_help_and_error_block(self):
        html = str(ExpenseClaimForm()['recipient_name'])

        self.assertIn('aria-describedby="id_recipient_name_helptext"', html)

    def test_an_amount_typed_with_a_comma_is_accepted(self):
        form = claim_form([png_upload()], amount='25,50')

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['amount'], Decimal('25.50'))

    def test_the_amount_is_a_decimal_text_input_not_a_browser_number(self):
        html = str(ExpenseClaimForm()['amount'])

        self.assertIn('type="text"', html)
        self.assertIn('inputmode="decimal"', html)
        self.assertNotIn('type="number"', html)

    def test_an_amount_below_the_minimum_names_the_limit_with_a_comma(self):
        form = claim_form([png_upload()], amount='0,00')

        self.assertFalse(form.is_valid())
        self.assertIn('0,01', form.errors['amount'][0])

    def test_bank_claim_without_an_iban_is_rejected_by_model_validation(self):
        form = claim_form([png_upload()], payment_method=ExpenseClaim.PAYMENT_BANK, bank_account='')

        self.assertFalse(form.is_valid())
        self.assertIn('bank_account', form.errors)
        self.assertIn('Bankkonto (IBAN) krävs för banköverföring.', form.errors['bank_account'])


class ExpenseClaimViewTests(TemporaryMediaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_member('owner-member', first_name='Eva', last_name='Testare')
        cls.other = make_member('other-member', first_name='Olle', last_name='Annan')
        cls.poster = make_member('poster-member', first_name='Poster', last_name='Testare')
        cls.staff = make_staff_member(
            'expenses-treasurer',
            permissions=('view_expenseclaim', 'change_expenseclaim', 'view_expensesignature'),
        )
        # On DaTe the staff groups also cover the photographer and the vote
        # counters; being staff must not by itself read a claim.
        cls.photographer = make_staff_member('expenses-photographer')
        cls.reader = make_member('expenses-claim-reader')
        cls.reader.user_permissions.add(
            Permission.objects.get(content_type__app_label='expenses', codename='view_expenseclaim')
        )
        cls.claim = make_claim(cls.owner)
        cls.receipt = make_receipt(cls.claim)
        cls.other_claim = make_claim(cls.other, recipient_name='Olle Annan')
        cls.pdf_claim = make_claim(cls.owner, recipient_name='PDF Testare')
        cls.pdf_claim.pdf.save(f'kostnadsersattning-{cls.pdf_claim.pk}.pdf', ContentFile(pdf_bytes()), save=True)
        mark_pdf_current(cls.pdf_claim)
        cls.no_pdf_claim = make_claim(cls.owner, recipient_name='Ingen PDF')
        cls.signature = make_signature(active=True)

    def login(self, member):
        self.client.force_login(member, backend='members.backends.AuthBackend')

    def test_anonymous_visitors_are_redirected_to_the_login_page(self):
        urls = (
            reverse('expenses:list'),
            reverse('expenses:create'),
            reverse('expenses:detail', args=[self.claim.pk]),
            reverse('expenses:receipt', args=[self.receipt.pk]),
            reverse('expenses:pdf', args=[self.pdf_claim.pk]),
            reverse('expenses:signature-image', args=[self.signature.pk]),
        )

        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertRedirects(
                    response,
                    f'{reverse("members:login")}?next={quote(url, safe="")}',
                    fetch_redirect_response=False,
                )

    def test_member_list_shows_only_their_own_claims(self):
        self.login(self.owner)

        response = self.client.get(reverse('expenses:list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Eva Testare')
        self.assertNotContains(response, 'Olle Annan')

    def test_the_board_sees_only_its_own_claims_on_the_site(self):
        # The board reviews from the notification mail and the admin; the site
        # tab is every member's own view.
        self.login(self.staff)

        response = self.client.get(reverse('expenses:list'))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Eva Testare')
        self.assertNotContains(response, 'Olle Annan')

    def test_owner_can_read_the_claim_detail_page(self):
        self.login(self.owner)

        response = self.client.get(reverse('expenses:detail', args=[self.claim.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Eva Testare')
        # Rendered through the Swedish locale, so the decimal separator is a comma.
        self.assertContains(response, '25,50 EUR')

    def test_the_board_gets_a_404_for_someone_elses_claim_page(self):
        self.login(self.staff)

        response = self.client.get(reverse('expenses:detail', args=[self.other_claim.pk]))

        self.assertEqual(response.status_code, 404)

    def test_another_member_gets_a_404_for_someone_elses_claim(self):
        self.login(self.other)

        response = self.client.get(reverse('expenses:detail', args=[self.claim.pk]))

        self.assertEqual(response.status_code, 404)

    def test_a_staff_group_without_the_claim_permission_sees_only_their_own_claims(self):
        self.login(self.photographer)
        make_claim(self.photographer, recipient_name='Fotografens eget')

        response = self.client.get(reverse('expenses:list'))

        self.assertContains(response, 'Fotografens eget')
        self.assertNotContains(response, 'Eva Testare')
        self.assertNotContains(response, 'Inskickad av')

    def test_a_staff_group_without_the_claim_permission_gets_a_404_for_an_other_claim(self):
        self.login(self.photographer)

        response = self.client.get(reverse('expenses:detail', args=[self.claim.pk]))

        self.assertEqual(response.status_code, 404)

    def test_a_staff_group_without_the_claim_permission_cannot_read_a_receipt(self):
        self.login(self.photographer)

        response = self.client.get(reverse('expenses:receipt', args=[self.receipt.pk]))

        self.assertEqual(response.status_code, 404)

    def test_a_staff_group_without_the_claim_permission_cannot_download_the_pdf(self):
        self.login(self.photographer)

        response = self.client.get(reverse('expenses:pdf', args=[self.pdf_claim.pk]))

        self.assertEqual(response.status_code, 404)

    def test_a_staff_group_without_the_signature_permission_cannot_read_the_signature(self):
        self.login(self.photographer)

        response = self.client.get(reverse('expenses:signature-image', args=[self.signature.pk]))

        self.assertEqual(response.status_code, 404)

    def test_a_reader_with_the_claim_permission_sees_only_their_own_claims_on_the_site(self):
        self.login(self.reader)

        response = self.client.get(reverse('expenses:list'))

        self.assertNotContains(response, 'Eva Testare')
        self.assertNotContains(response, 'Olle Annan')
        self.assertNotContains(response, 'Inskickad av')

    def test_the_signature_needs_its_own_permission(self):
        self.login(self.reader)

        response = self.client.get(reverse('expenses:signature-image', args=[self.signature.pk]))

        self.assertEqual(response.status_code, 404)

    def test_a_member_does_not_see_the_pdf_action(self):
        self.login(self.owner)

        response = self.client.get(reverse('expenses:detail', args=[self.pdf_claim.pk]))

        self.assertNotContains(response, reverse('expenses:pdf', args=[self.pdf_claim.pk]))

    def test_a_reader_with_only_the_change_permission_reads_the_files_the_admin_links(self):
        changer = make_member('expenses-change-only')
        give_treasurer_role(changer)
        changer.user_permissions.add(
            Permission.objects.get(content_type__app_label='expenses', codename='change_expenseclaim')
        )
        self.login(changer)

        listing = self.client.get(reverse('expenses:list'))
        detail = self.client.get(reverse('expenses:detail', args=[self.claim.pk]))
        receipt = self.client.get(reverse('expenses:receipt', args=[self.receipt.pk]))
        pdf = self.client.get(reverse('expenses:pdf', args=[self.pdf_claim.pk]))

        # The receipt and PDF views serve the admin's links; the claim pages on
        # the site stay the member's own.
        self.assertNotContains(listing, 'Eva Testare')
        self.assertEqual(detail.status_code, 404)
        self.assertEqual(receipt.status_code, 200)
        self.assertEqual(pdf.status_code, 200)

    def test_a_reader_with_only_the_change_signature_permission_reads_the_signature(self):
        changer = make_member('expenses-signature-changer')
        give_treasurer_role(changer)
        changer.user_permissions.add(
            Permission.objects.get(content_type__app_label='expenses', codename='change_expensesignature')
        )
        self.login(changer)

        response = self.client.get(reverse('expenses:signature-image', args=[self.signature.pk]))

        self.assertEqual(response.status_code, 200)

    def test_a_signed_claim_whose_pdf_is_stale_is_not_offered_for_download(self):
        signature = make_signature()
        claim = self.pdf_claim
        claim.signature = signature
        claim.signed_by = self.owner
        claim.treasurer_signature_date = date(2026, 3, 12)
        claim.save(update_fields=['signature', 'signed_by', 'treasurer_signature_date'])
        self.login(self.staff)

        download = self.client.get(reverse('expenses:pdf', args=[claim.pk]))

        self.assertEqual(download.status_code, 404)

    def test_owner_can_stream_their_receipt_file(self):
        self.login(self.owner)

        response = self.client.get(reverse('expenses:receipt', args=[self.receipt.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/png')
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(b''.join(response.streaming_content), image_bytes('PNG'))

    def test_staff_can_stream_any_receipt_file(self):
        self.login(self.staff)

        response = self.client.get(reverse('expenses:receipt', args=[self.receipt.pk]))

        self.assertEqual(response.status_code, 200)

    def test_another_member_gets_a_404_for_someone_elses_receipt(self):
        self.login(self.other)

        response = self.client.get(reverse('expenses:receipt', args=[self.receipt.pk]))

        self.assertEqual(response.status_code, 404)

    def test_receipt_file_missing_from_storage_is_a_404(self):
        self.login(self.owner)
        claim = make_claim(self.owner, recipient_name='Saknat kvitto')
        receipt = make_receipt(claim)
        receipt.file.storage.delete(receipt.file.name)

        response = self.client.get(reverse('expenses:receipt', args=[receipt.pk]))

        self.assertEqual(response.status_code, 404)

    def test_staff_can_download_the_generated_pdf_as_an_attachment(self):
        self.login(self.staff)

        response = self.client.get(reverse('expenses:pdf', args=[self.pdf_claim.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('attachment', response['Content-Disposition'])
        self.assertIn(f'kostnadsersattning-{self.pdf_claim.pk}.pdf', response['Content-Disposition'])
        self.assertEqual(response['Cache-Control'], 'private, no-store')

    def test_members_cannot_download_the_generated_pdf(self):
        self.login(self.owner)

        response = self.client.get(reverse('expenses:pdf', args=[self.pdf_claim.pk]))

        self.assertEqual(response.status_code, 404)

    def test_pdf_download_is_a_404_before_the_pdf_is_generated(self):
        self.login(self.staff)

        response = self.client.get(reverse('expenses:pdf', args=[self.no_pdf_claim.pk]))

        self.assertEqual(response.status_code, 404)

    def test_pdf_download_is_a_404_when_the_stored_file_is_missing(self):
        self.login(self.staff)
        claim = make_claim(self.owner, recipient_name='Försvunnen PDF')
        claim.pdf.save(f'kostnadsersattning-{claim.pk}.pdf', ContentFile(pdf_bytes()), save=True)
        mark_pdf_current(claim)
        claim.pdf.storage.delete(claim.pdf.name)

        response = self.client.get(reverse('expenses:pdf', args=[claim.pk]))

        self.assertEqual(response.status_code, 404)

    def test_staff_can_stream_a_signature_image(self):
        self.login(self.staff)

        response = self.client.get(reverse('expenses:signature-image', args=[self.signature.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/png')
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(b''.join(response.streaming_content), signature_bytes())

    def test_members_cannot_read_a_signature_image(self):
        self.login(self.owner)

        response = self.client.get(reverse('expenses:signature-image', args=[self.signature.pk]))

        self.assertEqual(response.status_code, 404)

    def test_a_signature_image_missing_from_storage_is_a_404(self):
        self.login(self.staff)
        signature = make_signature()
        signature.image.storage.delete(signature.image.name)

        response = self.client.get(reverse('expenses:signature-image', args=[signature.pk]))

        self.assertEqual(response.status_code, 404)

    def test_create_page_prefills_the_recipient_with_the_members_full_name(self):
        self.login(self.poster)

        response = self.client.get(reverse('expenses:create'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="Poster Testare"')

    def test_create_page_explains_the_recipient_in_every_ui_language(self):
        self.login(self.poster)
        expectations = {
            'sv': ('Mottagare', 'Vanligtvis ditt eget namn, den som ska få betalningen.'),
            'en': ('Recipient', 'Usually your own name, the person who should receive the payment.'),
            'fi': ('Vastaanottaja', 'Yleensä oma nimesi, henkilö joka vastaanottaa maksun.'),
        }
        for language, (label, help_text) in expectations.items():
            with self.subTest(language=language):
                # The language cookie is what date.middleware.LangMiddleware reads.
                self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
                with translation.override(language):
                    response = self.client.get(reverse('expenses:create'))
                self.assertContains(response, label)
                self.assertContains(response, help_text)

    def test_valid_submission_creates_claim_and_receipts_and_queues_the_pdf(self):
        self.login(self.poster)
        files = [png_upload('bild.png'), pdf_upload('bilaga.pdf')]

        # The task is queued on commit so the worker cannot read a claim whose
        # receipts are still uncommitted; the test transaction only commits
        # when the captured callbacks are executed.
        with (
            patch('expenses.views.generate_expense_pdf.delay') as delay,
            patch('expenses.views.notify_board_of_claim.delay') as board_mail,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(reverse('expenses:create'), claim_payload(receipts=files))

        claim = ExpenseClaim.objects.get(submitted_by=self.poster)
        self.assertRedirects(response, reverse('expenses:detail', args=[claim.pk]))
        self.assertEqual(claim.recipient_name, 'Eva Testare')
        self.assertEqual(claim.amount, Decimal('25.50'))
        self.assertEqual(claim.receipts.count(), 2)
        for receipt in claim.receipts.all():
            self.assertTrue(receipt.file.storage.exists(receipt.file.name))
        delay.assert_called_once_with(claim.pk)
        # The board's mail is a task of its own, with the site's address for its link.
        board_mail.assert_called_once_with(claim.pk, 'https://datateknologerna.org')

    def test_valid_submission_redirects_with_a_success_message(self):
        self.login(self.poster)

        with patch('expenses.views.generate_expense_pdf.delay'):
            response = self.client.post(reverse('expenses:create'), claim_payload(receipts=[png_upload()]), follow=True)

        claim = ExpenseClaim.objects.get(submitted_by=self.poster)
        self.assertRedirects(response, reverse('expenses:detail', args=[claim.pk]))
        self.assertContains(response, 'Kostnadsersättningen har skickats in.')

    def test_invalid_submission_renders_errors_and_creates_nothing(self):
        self.login(self.poster)

        with patch('expenses.views.generate_expense_pdf.delay') as delay:
            response = self.client.post(reverse('expenses:create'), claim_payload())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(ExpenseClaim.objects.filter(submitted_by=self.poster).count(), 0)
        self.assertEqual(ExpenseReceipt.objects.count(), 1)  # Only the receipt from setUpTestData.
        self.assertContains(response, 'Detta fält måste fyllas i.')
        delay.assert_not_called()

    def test_bank_submission_stores_the_formatted_iban(self):
        self.login(self.poster)

        with patch('expenses.views.generate_expense_pdf.delay'):
            self.client.post(
                reverse('expenses:create'),
                claim_payload(
                    payment_method=ExpenseClaim.PAYMENT_BANK,
                    bank_account='FI2112345600000785',
                    receipts=[png_upload()],
                ),
            )

        claim = ExpenseClaim.objects.get(submitted_by=self.poster)
        self.assertEqual(claim.bank_account, 'FI21 1234 5600 0007 85')

    def test_detail_page_renders_english_catalog_strings(self):
        # The language cookie is what date.middleware.LangMiddleware reads; the
        # translation override alone does not survive a real request.
        self.login(self.owner)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = 'en'

        with translation.override('en'):
            response = self.client.get(reverse('expenses:detail', args=[self.claim.pk]))

        self.assertContains(response, 'Expense claim')
        self.assertNotContains(response, 'Kostnadsersättning')


class ExpenseSignatureModelTests(TemporaryMediaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = make_member('signature-model-member')

    def test_activating_a_signature_deactivates_the_one_that_was_active(self):
        previous = make_signature(name='Förra året', active=True)
        renewed = make_signature(name='I år', active=True)

        previous.refresh_from_db()
        renewed.refresh_from_db()
        self.assertFalse(previous.is_active)
        self.assertTrue(renewed.is_active)

    def test_the_database_refuses_a_second_active_signature(self):
        previous = make_signature(name='Förra året', active=True)

        with self.assertRaises(IntegrityError), transaction.atomic():
            # bulk_create skips save(), so this reaches the partial unique index.
            ExpenseSignature.objects.bulk_create([ExpenseSignature(name='Dubbel', image='x.png', is_active=True)])

        self.assertTrue(ExpenseSignature.objects.get(pk=previous.pk).is_active)

    def test_the_stored_name_is_random_and_keeps_the_extension(self):
        signature = make_signature()

        path = Path(signature.image.name)
        self.assertEqual(path.parent, Path('expenses/signatures'))
        self.assertEqual(path.suffix, '.png')
        self.assertRegex(path.stem, r'^[0-9a-f]{32}$')

    def test_a_real_png_passes_validation(self):
        signature = ExpenseSignature(name='Eva Skattmästare', image=signature_upload())

        signature.full_clean()

    def test_a_renamed_file_that_is_not_an_image_is_refused(self):
        signature = ExpenseSignature(name='Eva Skattmästare', image=junk_upload('signatur.png'))

        with self.assertRaises(ValidationError) as raised:
            signature.full_clean()

        self.assertIn('Filen är inte en giltig bild.', raised.exception.message_dict['image'])

    def test_a_bmp_renamed_to_png_is_refused(self):
        buffer = io.BytesIO()
        Image.new('RGB', (10, 10), 'white').save(buffer, 'BMP')
        signature = ExpenseSignature(
            name='Eva Skattmästare',
            image=SimpleUploadedFile('signatur.png', buffer.getvalue(), content_type='image/png'),
        )

        with self.assertRaises(ValidationError):
            signature.full_clean()

    def test_an_image_over_the_size_cap_is_refused(self):
        with patch('expenses.models.MAX_SIGNATURE_BYTES', 10):
            signature = ExpenseSignature(name='Eva Skattmästare', image=signature_upload())

            with self.assertRaises(ValidationError) as raised:
                signature.full_clean()

        self.assertIn('Signaturbilden får vara högst', raised.exception.message_dict['image'][0])

    def test_a_signature_a_claim_was_signed_with_cannot_be_deleted(self):
        signature = make_signature()
        claim = make_claim(self.member)
        claim.signature = signature
        claim.save(update_fields=['signature'])

        with self.assertRaises(ProtectedError):
            signature.delete()


class GenerateExpensePdfTests(TemporaryMediaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = make_member('pdf-member', first_name='Eva', last_name='Testare')
        cls.claim = make_claim(cls.member, description='Taxi och tåg')
        make_receipt(cls.claim, name='bild.png')
        make_receipt(cls.claim, name='bilaga.pdf', content=pdf_bytes())

    def read_pdf(self, claim):
        with claim.pdf.storage.open(claim.pdf.name, 'rb') as handle:
            return handle.read()

    def test_generates_a_pdf_with_claim_image_and_appended_receipt_pages(self):
        generate_expense_pdf(self.claim.pk)

        self.claim.refresh_from_db()
        data = self.read_pdf(self.claim)
        self.assertTrue(data.startswith(b'%PDF-'))
        self.assertGreaterEqual(len(PdfReader(io.BytesIO(data)).pages), 3)
        self.assertIsNotNone(self.claim.pdf_generated_at)

    def test_small_receipts_share_one_page(self):
        claim = make_claim(self.member)
        for _ in range(3):
            make_receipt(claim, name='liten.png', content=image_bytes('PNG', size=(120, 60)))

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        self.assertEqual(len(PdfReader(io.BytesIO(self.read_pdf(claim))).pages), 2)

    def embedded_images(self, claim):
        images = []
        for page in PdfReader(io.BytesIO(self.read_pdf(claim))).pages:
            resources = page.get('/Resources') or {}
            for xobject in (resources.get('/XObject') or {}).values():
                xobject = xobject.get_object()
                if xobject.get('/Subtype') == '/Image':
                    images.append(xobject)
        return images

    def test_a_photo_is_embedded_as_jpeg_at_print_resolution(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='foto.png', content=image_bytes('PNG', size=(3000, 4000)))

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        [photo] = [image for image in self.embedded_images(claim) if image['/Height'] > 1000]
        # reportlab wraps the JPEG in ASCII85; the pixels stay JPEG-compressed.
        self.assertIn('/DCTDecode', photo['/Filter'])
        # Drawn at the content width, at 200 pixels per inch.
        self.assertAlmostEqual(photo['/Width'], CONTENT_WIDTH * 200 / 72, delta=1)

    def test_a_small_receipt_keeps_its_pixels(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='liten.png', content=image_bytes('PNG', size=(120, 60)))

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        sizes = [(image['/Width'], image['/Height']) for image in self.embedded_images(claim)]
        self.assertIn((120, 60), sizes)

    def test_the_submission_check_bounds_the_real_form(self):
        # A busy photo, a plain picture and a text PDF: the form built from them
        # must not be larger than the check promised the mail.
        receipts = [
            ('foto.png', noise_png((1600, 2200))),
            ('bild.png', image_bytes('PNG', size=(900, 1200))),
            ('digital.pdf', text_pdf_bytes(('Digitalt kvitto', 'Sida två'))),
        ]
        estimate, _merged = mailed_pdf_bytes([SimpleUploadedFile(name, content) for name, content in receipts])
        claim = make_claim(self.member)
        for name, content in receipts:
            make_receipt(claim, name=name, content=content)

        document = _build_document(claim, list(claim.receipts.all()))

        self.assertLessEqual(len(document), estimate)

    def test_the_longest_description_fits_the_form_allowance(self):
        # Only line breaks is the most lines, and pages, a capped description
        # makes; a line break counts once, so CRLF is no longer.
        for description in ('\r\n' * MAX_DESCRIPTION_LENGTH, 'a\n' * (MAX_DESCRIPTION_LENGTH // 2)):
            with self.subTest(lines=description.count('\n')):
                claim = make_claim(self.member, description=description)

                document = _build_document(claim, [])

                self.assertLessEqual(len(document), FORM_PAGE_BYTES)

    def test_large_receipts_take_the_pages_they_need(self):
        claim = make_claim(self.member)
        for _ in range(2):
            make_receipt(claim, name='stor.png', content=image_bytes('PNG', size=(1200, 1600)))

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        self.assertEqual(len(PdfReader(io.BytesIO(self.read_pdf(claim))).pages), 3)

    def test_a_small_receipt_follows_a_large_one_on_the_same_page(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='stor.png', content=image_bytes('PNG', size=(600, 700)))
        make_receipt(claim, name='liten.png', content=image_bytes('PNG', size=(150, 75)))

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        self.assertEqual(len(PdfReader(io.BytesIO(self.read_pdf(claim))).pages), 2)

    def test_a_digital_receipt_pdf_is_appended_with_its_pages_intact(self):
        claim = make_claim(self.member)
        make_receipt(
            claim,
            name='kvitto.pdf',
            content=text_pdf_bytes(('Digitalt kvitto 1', 'Digitalt kvitto 2')),
        )

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        reader = PdfReader(io.BytesIO(self.read_pdf(claim)))
        self.assertEqual(len(reader.pages), 3)
        self.assertIn('Digitalt kvitto 1', reader.pages[1].extract_text())
        self.assertIn('Digitalt kvitto 2', reader.pages[2].extract_text())

    def test_a_pdf_receipt_follows_the_image_pages(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='bild.png')
        make_receipt(claim, name='kvitto.pdf', content=text_pdf_bytes(('Digitalt kvitto',)))

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        reader = PdfReader(io.BytesIO(self.read_pdf(claim)))
        self.assertEqual(len(reader.pages), 3)
        self.assertIn('Digitalt kvitto', reader.pages[2].extract_text())

    def test_claim_page_carries_the_claim_details_and_bank_account(self):
        claim = make_claim(
            self.member,
            recipient_name='Eva Testare',
            description='Taxi',
            payment_method=ExpenseClaim.PAYMENT_BANK,
            bank_account='FI21 1234 5600 0007 85',
        )
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        text = PdfReader(io.BytesIO(self.read_pdf(claim))).pages[0].extract_text()
        self.assertIn('Eva Testare', text)
        # The form prints the amount with the euro sign and a decimal comma.
        self.assertIn('25,50', text)
        self.assertIn('€', text)
        self.assertIn('FI21 1234 5600 0007 85', text)

    def test_the_claim_page_carries_the_printed_forms_labels(self):
        claim = make_claim(self.member, recipient_name='Eva Testare', description='Taxi')
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        text = PdfReader(io.BytesIO(self.read_pdf(claim))).pages[0].extract_text()
        for label in (
            'KOSTNADSERSÄTTNING',
            'Mottagare',
            'Vad',
            'Summa',
            'Ersättning',
            'Kontant',
            'Bank, kontonummer:',
            'Beslutsdatum:',
            'Skattmästarens underskrift:',
            'Datum:',
        ):
            with self.subTest(label=label):
                self.assertIn(label, text)
        # The earlier, admin-shaped wording does not belong on the printed form.
        self.assertNotIn('Inlämningsdatum', text)
        self.assertNotIn('Beskrivning', text)
        self.assertNotIn('Belopp', text)
        self.assertNotIn('Betalningssätt', text)
        # The form's "insert your receipt" instruction is a template hint; the
        # system attaches the receipts, so it is not printed.
        self.assertNotIn('Infoga bild', text)

    @override_settings(
        EXPENSES_PDF_TEXT={
            'title': 'KULUKORVAUS',
            'recipient': 'Saaja',
            'signature': 'Rahastonhoitajan allekirjoitus:',
        }
    )
    def test_the_form_text_can_be_replaced_for_another_association(self):
        claim = make_claim(self.member, recipient_name='Eva Testare')
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        text = PdfReader(io.BytesIO(self.read_pdf(claim))).pages[0].extract_text()
        self.assertIn('KULUKORVAUS', text)
        self.assertIn('Saaja', text)
        self.assertIn('Rahastonhoitajan allekirjoitus:', text)
        self.assertNotIn('KOSTNADSERSÄTTNING', text)
        self.assertNotIn('Mottagare', text)

    def test_the_printed_form_embeds_its_typefaces(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        page = PdfReader(io.BytesIO(self.read_pdf(claim))).pages[0]
        embedded = []
        for ref in page['/Resources']['/Font'].values():
            font = ref.get_object()
            descriptor = font.get('/FontDescriptor')
            if descriptor is None:
                continue
            descriptor = descriptor.get_object()
            if any(key in descriptor for key in ('/FontFile', '/FontFile2', '/FontFile3')):
                embedded.append(font)
        # The regular and the bold face. A PDF that only names a standard font
        # leaves the advance widths to the viewer, and a wider substitute moves
        # the name into the mark and the label text over its rule.
        self.assertEqual(len(embedded), 2)
        for font in embedded:
            with self.subTest(font=str(font.get('/BaseFont'))):
                self.assertIn('LiberationSerif', str(font.get('/BaseFont')))
                self.assertIsNotNone(font.get('/Widths'))

    def test_an_approved_claim_carries_the_decision_date(self):
        claim = make_claim(
            self.member,
            status=ExpenseClaim.STATUS_APPROVED,
            reviewed_at=date(2026, 3, 10),
        )
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        text = PdfReader(io.BytesIO(self.read_pdf(claim))).pages[0].extract_text()
        self.assertIn('Beslutsdatum:', text)
        self.assertIn('10.03.2026', text)

    def test_the_date_row_stands_clear_of_the_signature_rule(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        positions = text_positions(self.read_pdf(claim))
        signature_y = next(y for text, _x, y, _size in positions if text == 'Skattmästarens underskrift:')
        date_y = next(y for text, _x, y, _size in positions if text == 'Datum:')
        # The two rows used to sit 18.65 pt apart, which read as one line. The
        # date keeps the signature rule and the signature image above it apart.
        self.assertGreaterEqual(signature_y - date_y, 28.0)

    def test_pdf_is_stored_under_a_random_name_in_the_pdf_directory(self):
        generate_expense_pdf(self.claim.pk)

        self.claim.refresh_from_db()
        path = Path(self.claim.pdf.name)
        self.assertEqual(path.parent, Path(f'expenses/pdfs/{timezone.localdate(self.claim.submitted_at).year}'))
        self.assertEqual(path.suffix, '.pdf')
        self.assertRegex(path.stem, r'^[0-9a-f]{32}$')

    def test_regenerating_replaces_the_old_stored_pdf(self):
        claim = make_claim(self.member, recipient_name='Ny PDF')
        make_receipt(claim, name='bild.png')
        generate_expense_pdf(claim.pk)
        claim.refresh_from_db()
        old_name = claim.pdf.name

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        self.assertNotEqual(claim.pdf.name, old_name)
        self.assertFalse(claim.pdf.storage.exists(old_name))
        self.assertTrue(claim.pdf.storage.exists(claim.pdf.name))
        self.assertTrue(self.read_pdf(claim).startswith(b'%PDF-'))

    def test_missing_claim_is_a_no_op(self):
        with self.assertLogs('date', level='WARNING') as logs:
            self.assertIsNone(generate_expense_pdf(10_000_000))

        self.assertTrue(any('10000000' in line for line in logs.output))

    def test_a_build_that_finished_after_the_claim_changed_is_not_stored(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='bild.png')
        state = render_state(claim)
        document = _build_document(claim, list(claim.receipts.all()))
        claim.description = 'Ändrad medan PDF:en byggdes'
        claim.save(update_fields=['description'])
        year = timezone.localdate(claim.submitted_at).year
        before = stored_pdfs(claim.pdf.storage, year)

        with self.assertLogs('date', level='WARNING') as logs:
            stored = _store_pdf(claim, state, document)

        self.assertEqual(stored_pdfs(claim.pdf.storage, year), before)

        self.assertFalse(stored)
        claim.refresh_from_db()
        self.assertFalse(claim.pdf)
        self.assertTrue(any(str(claim.pk) in line for line in logs.output))

    def test_the_worker_records_the_state_the_pdf_was_drawn_from(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        self.assertTrue(claim.pdf_is_current)
        claim.description = 'Ändrad efter bygget'
        claim.save(update_fields=['description'])
        self.assertFalse(claim.pdf_is_current)

    def test_an_exception_while_storing_removes_the_uploaded_file(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='bild.png')
        state = render_state(claim)
        document = _build_document(claim, list(claim.receipts.all()))
        year = timezone.localdate(claim.submitted_at).year
        before = stored_pdfs(claim.pdf.storage, year)

        with (
            patch.object(ExpenseClaim, 'save', side_effect=RuntimeError('database is down')),
            self.assertRaises(RuntimeError),
        ):
            _store_pdf(claim, state, document)

        self.assertEqual(stored_pdfs(claim.pdf.storage, year), before)

    def test_a_value_continued_after_a_page_break_keeps_the_form_font(self):
        claim = make_claim(self.member, description='Ord ' * 900)
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        value_runs = [run for run in text_positions(self.read_pdf(claim)) if abs(run[1] - VALUE_X) < 0.5]
        self.assertGreater(len(value_runs), 30)
        for text, _x, _y, size in value_runs:
            with self.subTest(text=text[:20]):
                self.assertEqual(round(size), BODY_SIZE)

    def test_a_long_description_does_not_push_the_payment_row_off_the_page(self):
        claim = make_claim(
            self.member,
            description='Ord ' * 260,
            payment_method=ExpenseClaim.PAYMENT_BANK,
            bank_account='FI21 1234 5600 0007 85',
        )
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        bank_lines = [(text, y) for text, _x, y, _size in text_positions(self.read_pdf(claim)) if 'FI21' in text]
        self.assertEqual(len(bank_lines), 1)
        self.assertGreaterEqual(bank_lines[0][1], MARGIN)

    def test_a_description_keeps_its_line_breaks(self):
        claim = make_claim(self.member, description='Första raden\nAndra raden')
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        text = PdfReader(io.BytesIO(self.read_pdf(claim))).pages[0].extract_text()
        self.assertIn('Första raden', text)
        self.assertIn('Andra raden', text)
        self.assertNotIn('Första raden Andra raden', text)

    def test_a_rotated_phone_photo_still_produces_a_pdf(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='telefon.jpg', content=exif_jpeg_bytes())

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        self.assertTrue(self.read_pdf(claim).startswith(b'%PDF-'))


class PdfHeaderLayoutTests(SimpleTestCase):
    """The association mark and the name have to share the header without touching."""

    def visible_left(self, box):
        logo = _logo_path()
        self.assertIsNotNone(logo)
        image_width, _image_height, (left, _top, _right, _bottom) = _logo_geometry(logo)
        return box[0] + left / image_width * box[2]

    def visible_right(self, box):
        logo = _logo_path()
        self.assertIsNotNone(logo)
        image_width, _image_height, (_left, _top, right, _bottom) = _logo_geometry(logo)
        return box[0] + right / image_width * box[2]

    def test_the_name_stops_before_the_mark(self):
        name = settings.CONTENT_VARIABLES['ASSOCIATION_NAME_FULL']

        size, box = _header_layout(name)

        self.assertIsNotNone(box)
        name_right = MARGIN + stringWidth(name, BOLD_FONT, size)
        self.assertLessEqual(name_right + HEADER_GAP, self.visible_left(box) + 0.01)
        self.assertLess(size, NAME_SIZE)

    def test_the_mark_is_aligned_to_the_right_content_margin(self):
        _size, box = _header_layout(settings.CONTENT_VARIABLES['ASSOCIATION_NAME_FULL'])

        self.assertAlmostEqual(self.visible_right(box), PAGE_WIDTH - MARGIN, places=2)

    def test_a_long_name_shrinks_the_mark_instead_of_touching_it(self):
        name = 'W' * 28

        size, box = _header_layout(name)

        self.assertIsNotNone(box)
        self.assertLess(box[2], LOGO_WIDTH)
        name_right = MARGIN + stringWidth(name, BOLD_FONT, size)
        self.assertLessEqual(name_right + HEADER_GAP, self.visible_left(box) + 0.01)

    def test_a_name_with_no_room_left_drops_the_mark(self):
        size, box = _header_layout('W' * 200)

        self.assertEqual(size, NAME_MIN_SIZE)
        self.assertIsNone(box)


class SignedExpensePdfTests(TemporaryMediaMixin, TestCase):
    """The stamp itself: the image on the form's signature rule, and the date."""

    SIGNATURE_PIXELS = (240, 90)

    @classmethod
    def setUpTestData(cls):
        cls.member = make_member('signed-pdf-member')
        cls.signature = make_signature(name='Eva Skattmästare', active=True)

    def read_pdf(self, claim):
        with claim.pdf.storage.open(claim.pdf.name, 'rb') as handle:
            return handle.read()

    def sign(self, claim, signature=None):
        claim.signature = signature or self.signature
        claim.signed_by = self.member
        claim.treasurer_signature_date = date(2026, 3, 12)
        claim.save(update_fields=['signature', 'signed_by', 'treasurer_signature_date'])
        return claim

    def test_a_signed_claim_carries_the_signature_image_and_the_date(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='bild.png')
        self.sign(claim)

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        data = self.read_pdf(claim)
        self.assertEqual(len(page_images_of_size(data, self.SIGNATURE_PIXELS)), 1)
        text = PdfReader(io.BytesIO(data)).pages[0].extract_text()
        self.assertIn('Skattmästarens underskrift:', text)
        self.assertIn('12.03.2026', text)

    def test_an_unsigned_claim_leaves_the_signature_rule_blank(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        data = self.read_pdf(claim)
        self.assertEqual(page_images_of_size(data, self.SIGNATURE_PIXELS), [])
        text = PdfReader(io.BytesIO(data)).pages[0].extract_text()
        self.assertIn('Skattmästarens underskrift:', text)
        self.assertNotIn('12.03.2026', text)

    def test_regenerating_after_a_rotation_keeps_the_signature_the_claim_was_signed_with(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='bild.png')
        self.sign(claim)
        generate_expense_pdf(claim.pk)
        # Next year's signature replaces the active one without touching claims.
        make_signature(name='Ny skattmästare', active=True, content=signature_bytes((320, 120)))

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        data = self.read_pdf(claim)
        self.assertEqual(len(page_images_of_size(data, self.SIGNATURE_PIXELS)), 1)
        self.assertEqual(page_images_of_size(data, (320, 120)), [])

    def test_a_signature_that_cannot_be_read_fails_the_build(self):
        # A PDF that says the claim is signed must carry the signature. A blank
        # line under the treasurer's name is worse than no fresh file at all.
        claim = make_claim(self.member)
        make_receipt(claim, name='bild.png')
        signature = make_signature(name='Eva Skattmästare')
        self.sign(claim, signature)
        signature.image.storage.delete(signature.image.name)

        with self.assertLogs('date', level='ERROR'), self.assertRaises(FileNotFoundError):
            generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        self.assertFalse(claim.pdf)


class ExpenseClaimAdminTests(TemporaryMediaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = make_staff_member(
            'expenses-admin',
            permissions=(
                'view_expenseclaim',
                'change_expenseclaim',
                'view_expensereceipt',
                'view_expensesignature',
                'add_expensesignature',
                'change_expensesignature',
                'delete_expensesignature',
            ),
        )
        cls.member = make_member('admin-claim-owner')
        cls.claim = make_claim(cls.member)
        cls.other_claim = make_claim(cls.member, recipient_name='Andra utlägget')
        cls.receipt = make_receipt(cls.claim)

    def setUp(self):
        self.client.force_login(self.staff, backend='members.backends.AuthBackend')

    def post_action(self, action, claims, follow=False):
        return self.client.post(
            reverse('admin:expenses_expenseclaim_changelist'),
            {
                'action': action,
                '_selected_action': [str(claim.pk) for claim in claims],
                'index': '0',
            },
            follow=follow,
        )

    def confirm_action(self, action, claims, follow=False, **form):
        """Submit the page on which an action asks for its date (and reason)."""
        return self.client.post(
            reverse('admin:expenses_expenseclaim_changelist'),
            {
                'action': action,
                'select_across': '0',
                '_selected_action': [str(claim.pk) for claim in claims],
                'apply': '1',
                **form,
            },
            follow=follow,
        )

    def step(self, claim, name, follow=False, **form):
        """Make one step from the claim's own buttons and submit its page."""
        return self.client.post(
            reverse('admin:expenses_expenseclaim_step', args=[claim.pk, name]),
            {'apply': '1', **form},
            follow=follow,
        )

    def decide(self, action, claims, follow=False, **form):
        form.setdefault('reviewed_at', timezone.localdate().isoformat())
        if action == 'mark_rejected':
            form.setdefault('decision_note', 'Kvittot saknas.')
        return self.confirm_action(action, claims, follow=follow, **form)

    def approve(self, claim):
        claim.status = ExpenseClaim.STATUS_APPROVED
        claim.reviewed_by = self.staff
        claim.reviewed_at = timezone.localdate()
        claim.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])
        return claim

    def test_admin_refuses_to_add_a_claim(self):
        response = self.client.get(reverse('admin:expenses_expenseclaim_add'))

        self.assertEqual(response.status_code, 403)

    def test_staff_can_read_the_changelist(self):
        response = self.client.get(reverse('admin:expenses_expenseclaim_changelist'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Eva Testare')
        self.assertContains(response, 'Andra utlägget')

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_mark_approved_updates_only_the_selected_rows(self, delay):
        response = self.decide('mark_approved', [self.claim])

        self.assertEqual(response.status_code, 302)
        self.claim.refresh_from_db()
        self.other_claim.refresh_from_db()
        self.assertEqual(self.claim.status, ExpenseClaim.STATUS_APPROVED)
        self.assertEqual(self.claim.reviewed_by, self.staff)
        self.assertEqual(self.claim.reviewed_at, timezone.localdate())
        self.assertEqual(self.other_claim.status, ExpenseClaim.STATUS_PENDING)
        self.assertIsNone(self.other_claim.reviewed_by)

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_a_decision_rebuilds_the_pdf_that_carries_the_decision_date(self, delay):
        # The rebuild is queued on commit; the test transaction only commits when
        # the captured callbacks are executed.
        with self.captureOnCommitCallbacks(execute=True):
            self.decide('mark_approved', [self.claim])

        delay.assert_called_once_with(self.claim.pk)

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_mark_rejected_updates_only_the_selected_rows(self, delay):
        response = self.decide('mark_rejected', [self.other_claim])

        self.assertEqual(response.status_code, 302)
        self.claim.refresh_from_db()
        self.other_claim.refresh_from_db()
        self.assertEqual(self.other_claim.status, ExpenseClaim.STATUS_REJECTED)
        self.assertEqual(self.other_claim.reviewed_by, self.staff)
        self.assertEqual(self.other_claim.reviewed_at, timezone.localdate())
        self.assertEqual(self.claim.status, ExpenseClaim.STATUS_PENDING)

    @patch('expenses.admin.generate_expense_pdf.delay', side_effect=RuntimeError('broker down'))
    def test_a_decision_that_cannot_queue_the_pdf_still_records_the_decision(self, delay):
        with self.assertLogs('date', level='ERROR'), self.captureOnCommitCallbacks(execute=True):
            response = self.decide('mark_approved', [self.claim])

        self.assertEqual(response.status_code, 302)
        self.claim.refresh_from_db()
        self.assertEqual(self.claim.status, ExpenseClaim.STATUS_APPROVED)
        delay.assert_called_once_with(self.claim.pk)

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_regenerate_pdf_queues_one_task_per_selected_claim(self, delay):
        response = self.post_action('regenerate_pdf', [self.claim, self.other_claim])

        self.assertEqual(response.status_code, 302)
        self.assertEqual(delay.call_count, 2)
        self.assertEqual({call.args[0] for call in delay.call_args_list}, {self.claim.pk, self.other_claim.pk})

    def test_inline_receipt_link_points_at_the_authenticated_receipt_view(self):
        inline = ExpenseReceiptInline(ExpenseClaim, admin.site)

        html = inline.receipt_link(self.receipt)

        self.assertIn(reverse('expenses:receipt', args=[self.receipt.pk]), html)

    def test_inline_refuses_adds_and_deletes(self):
        inline = ExpenseReceiptInline(ExpenseClaim, admin.site)
        request = RequestFactory().get('/')
        request.user = self.staff

        self.assertFalse(inline.has_add_permission(request))
        self.assertFalse(inline.has_delete_permission(request))

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_actions_do_not_overwrite_an_existing_decision(self, delay):
        self.claim.status = ExpenseClaim.STATUS_REJECTED
        self.claim.save(update_fields=['status'])

        self.decide('mark_approved', [self.claim])

        self.claim.refresh_from_db()
        self.assertEqual(self.claim.status, ExpenseClaim.STATUS_REJECTED)
        delay.assert_not_called()

    def test_a_signed_claim_shows_read_only_fields_in_the_change_form(self):
        claim = self.approve(self.claim)
        claim.signature = make_signature()
        claim.save(update_fields=['signature'])
        request = RequestFactory().get('/')
        request.user = self.staff
        model_admin = ExpenseClaimAdmin(ExpenseClaim, admin.site)

        readonly = model_admin.get_readonly_fields(request, claim)

        for field in ExpenseClaimAdmin.SIGNED_CLAIM_LOCKED_FIELDS:
            with self.subTest(field=field):
                self.assertIn(field, readonly)
        self.assertNotIn('amount', model_admin.get_readonly_fields(request, self.other_claim))

    def test_a_signed_claim_change_page_has_no_editable_value_fields(self):
        signature = make_signature()
        claim = self.approve(self.claim)
        claim.signature = signature
        claim.save(update_fields=['signature'])

        response = self.client.get(reverse('admin:expenses_expenseclaim_change', args=[claim.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Signerad av')
        self.assertNotContains(response, 'name="amount"')
        self.assertNotContains(response, 'name="bank_account"')
        self.assertNotContains(response, 'name="status"')

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_editing_a_claim_in_the_admin_rebuilds_its_pdf(self, delay):
        # The admin saves in a transaction and the rebuild is queued on commit.
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse('admin:expenses_expenseclaim_change', args=[self.other_claim.pk]),
                {
                    'recipient_name': self.other_claim.recipient_name,
                    'description': 'Ny beskrivning',
                    'amount': '25.50',
                    'payment_method': ExpenseClaim.PAYMENT_CASH,
                    'bank_account': '',
                    'status': ExpenseClaim.STATUS_PENDING,
                    'receipts-TOTAL_FORMS': '0',
                    'receipts-INITIAL_FORMS': '0',
                    'receipts-MIN_NUM_FORMS': '0',
                    'receipts-MAX_NUM_FORMS': '1000',
                },
            )

        self.assertEqual(response.status_code, 302)
        self.other_claim.refresh_from_db()
        self.assertEqual(self.other_claim.description, 'Ny beskrivning')
        delay.assert_called_once_with(self.other_claim.pk)

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_saving_a_claim_without_a_change_does_not_rebuild_its_pdf(self, delay):
        class UnchangedForm:
            changed_data = []

        request = RequestFactory().get('/')
        request.user = self.staff
        model_admin = ExpenseClaimAdmin(ExpenseClaim, admin.site)

        with self.captureOnCommitCallbacks(execute=True):
            model_admin.save_model(request, self.other_claim, UnchangedForm(), change=True)

        delay.assert_not_called()

    def test_a_signing_made_while_the_form_was_saved_refuses_the_edits(self):
        claim = self.other_claim
        signature = make_signature(name='Under sparningen')
        claim.pdf.save(f'kostnadsersattning-{claim.pk}.pdf', ContentFile(pdf_bytes()), save=True)
        mark_pdf_current(claim)
        original_save_form = ExpenseClaimAdmin.save_form

        def save_form(model_admin, request, form, change):
            # A signing and a rebuild land after the change form loaded the claim
            # but before its values are written.
            ExpenseClaim.objects.filter(pk=claim.pk).update(
                signature=signature,
                treasurer_signature_date=date(2026, 3, 12),
                pdf='expenses/pdfs/2026/newer.pdf',
            )
            return original_save_form(model_admin, request, form, change)

        url = reverse('admin:expenses_expenseclaim_change', args=[claim.pk])
        with (
            patch.object(ExpenseClaimAdmin, 'save_form', new=save_form),
            patch('expenses.admin.generate_expense_pdf.delay') as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                reverse('admin:expenses_expenseclaim_change', args=[claim.pk]),
                {
                    'recipient_name': claim.recipient_name,
                    'description': 'Ny beskrivning',
                    'amount': '25.50',
                    'payment_method': ExpenseClaim.PAYMENT_CASH,
                    'bank_account': '',
                    'status': ExpenseClaim.STATUS_PENDING,
                    'receipts-TOTAL_FORMS': '0',
                    'receipts-INITIAL_FORMS': '0',
                    'receipts-MIN_NUM_FORMS': '0',
                    'receipts-MAX_NUM_FORMS': '1000',
                },
            )

        # Back to the claim's page, which now shows the locked values, and the
        # edits were not written under the treasurer's signature.
        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.assertIn(
            'Kostnadsersättningen signerades medan sidan var öppen, så ändringarna sparades inte.',
            [str(message) for message in get_messages(response.wsgi_request)],
        )
        # The whole save is rolled back. Here that includes the stand-in signing,
        # which ran inside the admin's transaction; a real one is committed apart.
        claim.refresh_from_db()
        self.assertNotEqual(claim.description, 'Ny beskrivning')
        self.assertFalse(LogEntry.objects.filter(object_id=str(claim.pk)).exists())
        delay.assert_not_called()

    def test_changing_a_bank_claim_to_cash_removes_its_account(self):
        claim = make_claim(self.member, payment_method=ExpenseClaim.PAYMENT_BANK, bank_account='FI21 1234 5600 0007 85')

        with patch('expenses.admin.generate_expense_pdf.delay'), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse('admin:expenses_expenseclaim_change', args=[claim.pk]),
                {
                    'recipient_name': claim.recipient_name,
                    'description': claim.description,
                    'amount': '25.50',
                    # The account is still in the form, as the page drew it.
                    'payment_method': ExpenseClaim.PAYMENT_CASH,
                    'bank_account': claim.bank_account,
                    'receipts-TOTAL_FORMS': '0',
                    'receipts-INITIAL_FORMS': '0',
                    'receipts-MIN_NUM_FORMS': '0',
                    'receipts-MAX_NUM_FORMS': '1000',
                },
            )

        self.assertEqual(response.status_code, 302)
        claim.refresh_from_db()
        self.assertEqual(claim.payment_method, ExpenseClaim.PAYMENT_CASH)
        self.assertEqual(claim.bank_account, '')

    def test_the_change_form_does_not_change_the_decision(self):
        # The decision is made through the actions, which write its date, decider
        # and reason together; a posted status is not a form field.
        with patch('expenses.admin.generate_expense_pdf.delay'), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse('admin:expenses_expenseclaim_change', args=[self.other_claim.pk]),
                {
                    'recipient_name': self.other_claim.recipient_name,
                    'description': self.other_claim.description,
                    'amount': '25.50',
                    'payment_method': ExpenseClaim.PAYMENT_CASH,
                    'bank_account': '',
                    'status': ExpenseClaim.STATUS_APPROVED,
                    'reviewed_by': self.staff.pk,
                    'reviewed_at': '2026-11-29',
                    'receipts-TOTAL_FORMS': '0',
                    'receipts-INITIAL_FORMS': '0',
                    'receipts-MIN_NUM_FORMS': '0',
                    'receipts-MAX_NUM_FORMS': '1000',
                },
            )

        self.assertEqual(response.status_code, 302)
        self.other_claim.refresh_from_db()
        self.assertEqual(self.other_claim.status, ExpenseClaim.STATUS_PENDING)
        self.assertIsNone(self.other_claim.reviewed_at)
        self.assertIsNone(self.other_claim.reviewed_by)

    def test_a_used_signature_image_cannot_be_replaced(self):
        signature = make_signature(name='Använd')
        claim = self.approve(self.claim)
        claim.signature = signature
        claim.save(update_fields=['signature'])
        before = signature.image.name

        response = self.client.get(reverse('admin:expenses_expensesignature_change', args=[signature.pk]))
        self.assertNotContains(response, 'name="image"')
        self.assertNotContains(response, signature.image.url)

        self.client.post(
            reverse('admin:expenses_expensesignature_change', args=[signature.pk]),
            {'name': signature.name, 'image': signature_upload('ny.png'), 'scale': '100', 'is_active': 'on'},
        )

        signature.refresh_from_db()
        self.assertEqual(signature.image.name, before)
        self.assertTrue(signature.is_active)

    def test_an_unused_signature_image_can_still_be_replaced(self):
        signature = make_signature(name='Oanvänd')
        before = signature.image.name

        self.client.post(
            reverse('admin:expenses_expensesignature_change', args=[signature.pk]),
            {'name': signature.name, 'image': signature_upload('ny.png'), 'scale': '100', 'is_active': 'on'},
        )

        signature.refresh_from_db()
        self.assertNotEqual(signature.image.name, before)

    def test_a_view_only_signature_page_does_not_render_the_storage_url(self):
        viewer = make_staff_member('signature-viewer', permissions=('view_expensesignature',))
        signature = make_signature(name='Endast läs')
        self.client.force_login(viewer, backend='members.backends.AuthBackend')

        response = self.client.get(reverse('admin:expenses_expensesignature_change', args=[signature.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, signature.image.url)
        self.assertNotContains(response, signature.image.name)
        self.assertContains(response, reverse('expenses:signature-image', args=[signature.pk]))

    def test_the_admin_pdf_link_is_withheld_while_the_pdf_is_stale(self):
        signature = make_signature()
        claim = self.approve(self.claim)
        claim.pdf.save(f'kostnadsersattning-{claim.pk}.pdf', ContentFile(pdf_bytes()), save=True)
        mark_pdf_current(claim)
        model_admin = ExpenseClaimAdmin(ExpenseClaim, admin.site)
        self.assertIn('href', model_admin.pdf_download_link(claim))

        # A signing without a rebuild leaves the stored document behind the record.
        claim.signature = signature
        claim.treasurer_signature_date = date(2026, 3, 12)
        claim.save(update_fields=['signature', 'treasurer_signature_date'])

        self.assertEqual(model_admin.pdf_download_link(claim), 'PDF:en är inte uppdaterad än.')

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_stamp_signature_signs_an_approved_claim(self, delay):
        signature = make_signature(name='Eva Skattmästare', active=True)
        claim = self.approve(self.claim)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm_action('stamp_signature', [claim])

        self.assertEqual(response.status_code, 302)
        claim.refresh_from_db()
        self.assertEqual(claim.signature, signature)
        self.assertEqual(claim.signed_by, self.staff)
        self.assertEqual(claim.treasurer_signature_date, timezone.localdate())
        delay.assert_called_once_with(claim.pk)

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_stamp_signature_leaves_a_claim_that_is_not_approved_alone(self, delay):
        make_signature(active=True)

        response = self.confirm_action('stamp_signature', [self.claim], follow=True)

        self.claim.refresh_from_db()
        self.assertIsNone(self.claim.signature)
        delay.assert_not_called()
        self.assertContains(response, 'inte var godkända')

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_stamp_signature_does_not_replace_an_existing_signature(self, delay):
        previous = make_signature(name='Förra året', active=True)
        claim = self.approve(self.claim)
        claim.signature = previous
        claim.save(update_fields=['signature'])
        make_signature(name='I år', active=True)

        self.confirm_action('stamp_signature', [claim])

        claim.refresh_from_db()
        self.assertEqual(claim.signature, previous)
        delay.assert_not_called()

    def test_stamp_signature_without_an_active_signature_signs_nothing(self):
        claim = self.approve(self.claim)

        response = self.confirm_action('stamp_signature', [claim], follow=True)

        claim.refresh_from_db()
        self.assertIsNone(claim.signature)
        self.assertContains(response, 'Ingen aktiv signatur finns')

    @patch('expenses.admin.generate_expense_pdf.delay', side_effect=RuntimeError('broker down'))
    def test_a_signing_stands_when_its_pdf_cannot_be_queued(self, delay):
        signature = make_signature(active=True)
        claim = self.approve(self.claim)
        claim.pdf.save(f'kostnadsersattning-{claim.pk}.pdf', ContentFile(pdf_bytes()), save=True)
        mark_pdf_current(claim)
        model_admin = ExpenseClaimAdmin(ExpenseClaim, admin.site)
        self.assertTrue(model_admin.pdf_ready(claim))

        # The warning is written after commit, when the test client's response
        # is already done, so it is read from the admin call itself.
        with (
            patch.object(ExpenseClaimAdmin, 'message_user') as message_user,
            self.assertLogs('date', level='ERROR'),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.confirm_action('stamp_signature', [claim])

        url = (
            reverse('admin:expenses_expenseclaim_changelist') + '?' + urlencode({'id__in': claim.pk, 'archive': 'all'})
        )
        self.assertIn(
            f'PDF:en kunde inte köas för {claim}. '
            f'<a href="{url.replace("&", "&amp;")}">Visa dem och kör Generera PDF på nytt.</a>',
            [str(call.args[1]) for call in message_user.call_args_list],
        )
        # The link lists just that claim, whatever filter the step returned to.
        self.assertEqual(self.client.get(url).context['cl'].result_count, 1)
        delay.assert_called_once_with(claim.pk)
        claim.refresh_from_db()
        self.assertEqual(claim.signature, signature)
        # The unsigned file no longer matches the claim: it is not offered for
        # download, and the list's PDF column shows it as out of date.
        self.assertFalse(claim.pdf_is_current)
        self.assertFalse(model_admin.pdf_ready(claim))

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_clear_signature_removes_the_signing_and_rebuilds_the_pdf(self, delay):
        signature = make_signature(active=True)
        claim = self.approve(self.claim)
        claim.signature = signature
        claim.signed_by = self.staff
        claim.treasurer_signature_date = timezone.localdate()
        claim.save(update_fields=['signature', 'signed_by', 'treasurer_signature_date'])

        with self.captureOnCommitCallbacks(execute=True):
            self.step(claim, 'unsign')

        claim.refresh_from_db()
        self.assertIsNone(claim.signature)
        self.assertIsNone(claim.signed_by)
        self.assertIsNone(claim.treasurer_signature_date)
        delay.assert_called_once_with(claim.pk)

    def test_a_new_signature_upload_records_the_uploader(self):
        response = self.client.post(
            reverse('admin:expenses_expensesignature_add'),
            {'name': 'Eva Skattmästare', 'image': signature_upload(), 'scale': '100', 'is_active': 'on'},
        )

        self.assertEqual(response.status_code, 302)
        signature = ExpenseSignature.objects.get(name='Eva Skattmästare')
        self.assertEqual(signature.uploaded_by, self.staff)
        self.assertTrue(signature.is_active)

    def test_activating_a_new_signature_in_the_admin_deactivates_the_previous_one(self):
        previous = make_signature(name='Förra året', active=True)
        renewed = make_signature(name='I år')

        self.client.post(
            reverse('admin:expenses_expensesignature_change', args=[renewed.pk]),
            {'name': renewed.name, 'image': signature_upload(), 'scale': '100', 'is_active': 'on'},
        )

        previous.refresh_from_db()
        renewed.refresh_from_db()
        self.assertFalse(previous.is_active)
        self.assertTrue(renewed.is_active)

    def test_the_signature_preview_points_at_the_authenticated_image_view(self):
        signature = make_signature()
        model_admin = ExpenseSignatureAdmin(ExpenseSignature, admin.site)

        html = model_admin.image_preview(signature)

        self.assertIn(reverse('expenses:signature-image', args=[signature.pk]), html)

    def test_the_signature_preview_is_empty_before_the_object_is_saved(self):
        model_admin = ExpenseSignatureAdmin(ExpenseSignature, admin.site)

        self.assertEqual(model_admin.image_preview(ExpenseSignature()), '-')

    def test_a_signature_a_claim_was_signed_with_cannot_be_deleted_in_the_admin(self):
        signature = make_signature()
        claim = self.approve(self.claim)
        claim.signature = signature
        claim.save(update_fields=['signature'])
        model_admin = ExpenseSignatureAdmin(ExpenseSignature, admin.site)
        request = RequestFactory().get('/')
        request.user = self.staff

        self.assertFalse(model_admin.has_delete_permission(request, signature))
        self.assertTrue(model_admin.has_delete_permission(request, make_signature(name='Oanvänd')))

    def test_the_signed_column_follows_the_signature(self):
        model_admin = ExpenseClaimAdmin(ExpenseClaim, admin.site)
        claim = self.approve(self.claim)
        self.assertFalse(model_admin.signed(claim))

        claim.signature = make_signature()
        claim.save(update_fields=['signature'])

        self.assertTrue(model_admin.signed(claim))

    def test_the_signed_filter_separates_signed_from_unsigned_claims(self):
        signature = make_signature(active=True)
        signed_claim = self.approve(self.claim)
        signed_claim.signature = signature
        signed_claim.save(update_fields=['signature'])

        unsigned = self.client.get(reverse('admin:expenses_expenseclaim_changelist'), {'signed': 'no'})
        signed = self.client.get(reverse('admin:expenses_expenseclaim_changelist'), {'signed': 'yes'})

        unsigned_claims = set(unsigned.context['cl'].queryset)
        signed_claims = set(signed.context['cl'].queryset)
        self.assertNotIn(signed_claim, unsigned_claims)
        self.assertIn(self.other_claim, unsigned_claims)
        self.assertIn(signed_claim, signed_claims)
        self.assertNotIn(self.other_claim, signed_claims)

    def test_the_signature_picker_offers_the_accepted_image_formats(self):
        html = str(ExpenseSignatureForm()['image'])

        self.assertIn('accept="image/png,image/jpeg,image/webp"', html)

    def test_the_admin_amount_field_shows_and_takes_a_comma(self):
        form = ExpenseClaimAdminForm()

        self.assertTrue(form.fields['amount'].localize)
        self.assertIn('inputmode="decimal"', str(form['amount']))
        self.assertIn('value="25,50"', str(ExpenseClaimAdminForm(instance=self.claim)['amount']))

    def test_the_signature_link_shows_the_stored_signature(self):
        model_admin = ExpenseClaimAdmin(ExpenseClaim, admin.site)
        signature = make_signature(name='Eva Skattmästare')
        claim = self.approve(self.claim)

        self.assertEqual(model_admin.signature_link(claim), 'Inte signerad')

        claim.signature = signature
        claim.save(update_fields=['signature'])
        html = model_admin.signature_link(claim)

        self.assertIn(reverse('admin:expenses_expensesignature_change', args=[signature.pk]), html)
        self.assertIn('Eva Skattmästare', html)

    def test_the_signature_change_page_renders_the_preview(self):
        signature = make_signature(name='Eva Skattmästare')

        response = self.client.get(reverse('admin:expenses_expensesignature_change', args=[signature.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('expenses:signature-image', args=[signature.pk]))

    def test_the_signature_field_does_not_expose_the_storage_url(self):
        signature = make_signature(name='Eva Skattmästare')

        response = self.client.get(reverse('admin:expenses_expensesignature_change', args=[signature.pk]))

        # The image lives in private storage, so its URL is either unsigned or a
        # presigned S3 link; the field must not hand it out next to the
        # permission-checked preview.
        self.assertNotContains(response, signature.image.url)
        self.assertNotContains(response, signature.image.name)

    def test_the_claim_change_page_shows_the_signature_it_was_signed_with(self):
        signature = make_signature(name='Eva Skattmästare')
        claim = self.approve(self.claim)
        claim.signature = signature
        claim.signed_by = self.staff
        claim.treasurer_signature_date = timezone.localdate()
        claim.save(update_fields=['signature', 'signed_by', 'treasurer_signature_date'])

        response = self.client.get(reverse('admin:expenses_expenseclaim_change', args=[claim.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Eva Skattmästare')
        self.assertContains(response, 'Signerad av')


class ExpensesCapabilityOffTests(TemporaryMediaMixin, TestCase):
    """The admin keeps rendering when `EXPENSES_ENABLED=False` removes the site routes."""

    @classmethod
    def setUpTestData(cls):
        cls.staff = make_staff_member(
            'expenses-off-admin',
            permissions=(
                'view_expenseclaim',
                'change_expenseclaim',
                'view_expensereceipt',
                'view_expensesignature',
                'change_expensesignature',
            ),
        )
        cls.claim = make_claim(make_member('off-claim-owner'))
        cls.claim.pdf.save(f'kostnadsersattning-{cls.claim.pk}.pdf', ContentFile(pdf_bytes()), save=True)
        mark_pdf_current(cls.claim)
        cls.receipt = make_receipt(cls.claim)
        cls.signature = make_signature(name='Avstängd')

    def setUp(self):
        self.client.force_login(self.staff, backend='members.backends.AuthBackend')

    def get_without_site_routes(self, url):
        # core/urls/date.py mounts the expenses routes only when the capability is
        # on, so reversing one then raises NoReverseMatch. The URLconf is built at
        # import time, so the missing route is simulated on the admin's own lookup.
        def failing_reverse(name, *args, **kwargs):
            if name.startswith('expenses:'):
                raise NoReverseMatch(name)
            return reverse(name, *args, **kwargs)

        with patch('expenses.admin.reverse', side_effect=failing_reverse):
            return self.client.get(url)

    def test_the_claim_change_page_renders_without_the_site_routes(self):
        response = self.get_without_site_routes(reverse('admin:expenses_expenseclaim_change', args=[self.claim.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Ladda ned PDF')
        self.assertContains(response, f'Kvitto #{self.receipt.pk}')

    def test_the_claim_change_page_offers_no_view_on_site_shortcut(self):
        response = self.get_without_site_routes(reverse('admin:expenses_expenseclaim_change', args=[self.claim.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'viewsitelink')

    def test_the_signature_change_page_renders_without_the_site_routes(self):
        response = self.get_without_site_routes(
            reverse('admin:expenses_expensesignature_change', args=[self.signature.pk])
        )

        self.assertEqual(response.status_code, 200)


class ReceiptSafetyLimitTests(TemporaryMediaMixin, TestCase):
    """Inputs that would expand into a large decode are refused by the form."""

    @classmethod
    def setUpTestData(cls):
        cls.member = make_member('limits-member')

    def assert_receipts_rejected(self, form, message_fragment):
        self.assertFalse(form.is_valid())
        self.assertIn('receipts', form.errors)
        self.assertIn(message_fragment, form.errors['receipts'][0])

    def test_image_above_the_pixel_cap_is_rejected(self):
        with patch('expenses.forms.MAX_IMAGE_PIXELS', 50):
            form = claim_form(files=[png_upload()])
            self.assert_receipts_rejected(form, 'för många pixlar')

    def test_pdf_above_the_page_cap_is_rejected(self):
        with patch('expenses.forms.MAX_PDF_PAGES', 0):
            form = claim_form(files=[pdf_upload()])
            self.assert_receipts_rejected(form, 'för många sidor')

    def test_image_content_with_a_disallowed_format_is_rejected(self):
        buffer = io.BytesIO()
        Image.new('RGB', (10, 10), 'white').save(buffer, 'BMP')
        upload = SimpleUploadedFile('kvitto.jpg', buffer.getvalue())

        form = claim_form(files=[upload])

        self.assert_receipts_rejected(form, 'giltig bild')

    def test_decompression_bomb_error_is_a_validation_error(self):
        with patch('expenses.forms.Image.open', side_effect=Image.DecompressionBombError('bomb')):
            form = claim_form(files=[png_upload()])
            self.assert_receipts_rejected(form, 'giltig bild')


class ExpenseListPaginationTests(TemporaryMediaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = make_member('pagination-member')
        for _ in range(51):
            make_claim(cls.member)

    def test_claims_are_paginated_fifty_per_page(self):
        self.client.force_login(self.member)

        first = self.client.get(reverse('expenses:list'))
        second = self.client.get(reverse('expenses:list'), {'page': 2})

        self.assertEqual(len(first.context['claims']), 50)
        self.assertContains(first, '?page=2')
        self.assertEqual(len(second.context['claims']), 1)
        self.assertContains(second, '2 / 2')


class EnqueueFailureTests(SimpleTestCase):
    def test_broker_failure_is_logged_and_swallowed(self):
        with patch('expenses.views.generate_expense_pdf.delay', side_effect=RuntimeError('broker down')) as delay:
            with self.assertLogs('date', level='ERROR') as logs:
                _enqueue(generate_expense_pdf, 7)

        delay.assert_called_once_with(7)
        self.assertTrue(any('7' in line for line in logs.output))


class PdfRobustnessTests(TemporaryMediaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = make_member('pdf-robustness-member')

    def read_pdf(self, claim):
        with claim.pdf.storage.open(claim.pdf.name, 'rb') as handle:
            return handle.read()

    def test_unreadable_image_receipt_does_not_abort_the_pdf(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='trasig.jpg', content=b'inte en bild')
        make_receipt(claim, name='bild.png')

        with self.assertLogs('date', level='ERROR'):
            generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        self.assertTrue(self.read_pdf(claim).startswith(b'%PDF-'))

    def test_a_receipt_that_cannot_be_decoded_gets_a_stand_in_page(self):
        claim = make_claim(self.member)
        make_receipt(claim, name='trasig.jpg', content=truncated_jpeg_bytes())
        make_receipt(claim, name='bild.png')

        with self.assertLogs('date', level='ERROR'):
            generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        reader = PdfReader(io.BytesIO(self.read_pdf(claim)))
        text = ''.join(page.extract_text() or '' for page in reader.pages)
        self.assertIn('kunde inte bäddas in', text)

    def test_long_description_continues_on_new_pages(self):
        claim = make_claim(self.member, description='Ord ' * 2000)
        make_receipt(claim, name='bild.png')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        reader = PdfReader(io.BytesIO(self.read_pdf(claim)))
        self.assertGreaterEqual(len(reader.pages), 3)

    def test_unicode_outside_latin1_is_replaced_instead_of_crashing(self):
        claim = make_claim(self.member, recipient_name='Yamada 太郎', description='東京の交通費')

        generate_expense_pdf(claim.pk)

        claim.refresh_from_db()
        self.assertTrue(self.read_pdf(claim).startswith(b'%PDF-'))


class PdfTextWrappingTests(SimpleTestCase):
    def canvas(self):
        return canvas.Canvas(io.BytesIO(), pagesize=A4)

    def test_a_word_wider_than_the_column_is_broken_into_pieces(self):
        canvas_ = self.canvas()
        word = 'https://example.com/' + 'a' * 200

        lines = _wrap(canvas_, word, 'Times-Roman', BODY_SIZE, VALUE_WIDTH)

        self.assertGreater(len(lines), 1)
        for line in lines:
            with self.subTest(line=line[:20]):
                self.assertLessEqual(canvas_.stringWidth(line, 'Times-Roman', BODY_SIZE), VALUE_WIDTH)

    def test_line_breaks_in_a_value_are_kept(self):
        lines = _wrap(self.canvas(), 'Första\n\nAndra', 'Times-Roman', BODY_SIZE, VALUE_WIDTH)

        self.assertEqual(lines, ['Första', '', 'Andra'])

    def test_a_label_too_long_for_its_column_is_shrunk(self):
        canvas_ = self.canvas()
        label = 'X' * 18

        size = _draw_label(canvas_, LABEL_X, 500, label, VALUE_X - 4)

        self.assertLess(size, BODY_SIZE)
        self.assertLessEqual(LABEL_X + canvas_.stringWidth(label, 'Times-Bold', size), VALUE_X - 4)


class ReceiptImageTests(SimpleTestCase):
    def test_a_receipt_with_an_exif_orientation_is_turned_upright(self):
        # Orientation 6 means "rotate 90 degrees clockwise to display": the stored
        # 80x40 landscape pixels are really a 40x80 portrait photo.
        picture = _receipt_image(exif_jpeg_bytes(size=(80, 40), orientation=6))

        self.assertEqual(picture.size, (40, 80))

    def test_a_busy_photo_stays_under_the_cap(self):
        picture = Image.open(io.BytesIO(noise_png((2000, 2800))))

        data = _print_jpeg(picture, CONTENT_WIDTH, PAGE_HEIGHT - 2 * MARGIN)

        self.assertLessEqual(len(data), MAX_RECEIPT_JPEG_BYTES)

    def test_a_receipt_without_an_orientation_is_left_as_stored(self):
        picture = _receipt_image(image_bytes('PNG', size=(30, 20)))

        self.assertEqual(picture.size, (30, 20))


class TreasurerWorkflowTests(TemporaryMediaMixin, TestCase):
    """Decision date and reason, payment and archive, signature size, board mail."""

    @classmethod
    def setUpTestData(cls):
        cls.staff = make_staff_member(
            'workflow-treasurer',
            permissions=(
                'view_expenseclaim',
                'change_expenseclaim',
                'view_expensesignature',
                'change_expensesignature',
            ),
        )
        cls.member = make_member('workflow-member', first_name='Eva', last_name='Testare')
        cls.signature = make_signature(name='Skattmästare 2026', active=True)
        cls.meeting = timezone.localdate() - timedelta(days=14)

    def setUp(self):
        self.client.force_login(self.staff, backend='members.backends.AuthBackend')

    def confirm(self, action, claims, **form):
        return self.client.post(
            reverse('admin:expenses_expenseclaim_changelist'),
            {
                'action': action,
                'select_across': '0',
                '_selected_action': [str(claim.pk) for claim in claims],
                'apply': '1',
                **form,
            },
        )

    def step(self, claim, name, query='', **form):
        return self.client.post(
            reverse('admin:expenses_expenseclaim_step', args=[claim.pk, name]) + query,
            {'apply': '1', **form},
        )

    def signed_claim(self, paid_at=None, **overrides):
        claim = make_claim(
            self.member,
            status=ExpenseClaim.STATUS_APPROVED,
            reviewed_by=self.staff,
            reviewed_at=self.meeting,
            **overrides,
        )
        # Signed and paid in one save: the database refuses a paid claim
        # without a signature, even for a moment.
        claim.signature = self.signature
        claim.signed_by = self.staff
        claim.treasurer_signature_date = timezone.localdate()
        claim.paid_at = paid_at
        claim.save(update_fields=['signature', 'signed_by', 'treasurer_signature_date', 'paid_at'])
        return claim

    # The decision page

    def test_a_decision_action_first_asks_for_the_date_and_changes_nothing(self):
        claim = make_claim(self.member)

        response = self.client.post(
            reverse('admin:expenses_expenseclaim_changelist'),
            {'action': 'mark_approved', '_selected_action': [str(claim.pk)], 'index': '0'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Beslutsdatum')
        self.assertContains(response, f'value="{timezone.localdate().isoformat()}"')
        claim.refresh_from_db()
        self.assertEqual(claim.status, ExpenseClaim.STATUS_PENDING)

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_approving_records_the_boards_date_not_today(self, delay):
        claim = make_claim(self.member)

        response = self.confirm('mark_approved', [claim], reviewed_at=self.meeting.isoformat())

        self.assertEqual(response.status_code, 302)
        claim.refresh_from_db()
        self.assertEqual(claim.status, ExpenseClaim.STATUS_APPROVED)
        self.assertEqual(claim.reviewed_at, self.meeting)
        self.assertEqual(claim.reviewed_by, self.staff)

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_rejecting_needs_a_reason_and_records_it(self, delay):
        claim = make_claim(self.member)

        refused = self.confirm('mark_rejected', [claim], reviewed_at=self.meeting.isoformat(), decision_note='  ')
        claim.refresh_from_db()
        self.assertEqual(refused.status_code, 200)
        self.assertEqual(claim.status, ExpenseClaim.STATUS_PENDING)

        self.confirm('mark_rejected', [claim], reviewed_at=self.meeting.isoformat(), decision_note='Kvittot saknas.')
        claim.refresh_from_db()
        self.assertEqual(claim.status, ExpenseClaim.STATUS_REJECTED)
        self.assertEqual(claim.decision_note, 'Kvittot saknas.')

    def test_a_decision_date_in_the_future_is_refused(self):
        claim = make_claim(self.member)
        tomorrow = timezone.localdate() + timedelta(days=1)

        response = self.confirm('mark_approved', [claim], reviewed_at=tomorrow.isoformat())

        self.assertContains(response, 'Datumet kan inte vara i framtiden.')
        claim.refresh_from_db()
        self.assertEqual(claim.status, ExpenseClaim.STATUS_PENDING)

    # Paid and the archive

    def test_paying_records_the_date_on_signed_claims_only(self):
        signed = self.signed_claim()
        unsigned = make_claim(
            self.member, status=ExpenseClaim.STATUS_APPROVED, reviewed_by=self.staff, reviewed_at=self.meeting
        )
        already = self.signed_claim(paid_at=self.meeting)
        paid_on = timezone.localdate() - timedelta(days=1)

        response = self.confirm('mark_paid', [signed, unsigned, already], paid_at=paid_on.isoformat())

        self.assertEqual(response.status_code, 302)
        for claim in (signed, unsigned, already):
            claim.refresh_from_db()
        self.assertEqual(signed.paid_at, paid_on)
        self.assertIsNone(unsigned.paid_at)
        self.assertEqual(already.paid_at, self.meeting)

    def test_paying_says_where_the_claim_went(self):
        # A paid claim leaves the default list, so the message links the archive.
        claim = self.signed_claim()

        response = self.client.post(
            reverse('admin:expenses_expenseclaim_step', args=[claim.pk, 'pay']),
            {'apply': '1', 'paid_at': self.meeting.isoformat()},
            follow=True,
        )

        archive = reverse('admin:expenses_expenseclaim_changelist') + '?archive=paid'
        self.assertContains(response, f'<a href="{archive}">Visa arkivet</a>', html=True)

    def test_the_archive_is_a_tab_over_the_list(self):
        from core.admin_ui import get_tabs

        url = reverse('admin:expenses_expenseclaim_changelist')
        for query, active in (('', 'Obetalda'), ('?archive=paid', 'Betalda'), ('?archive=all', 'Alla')):
            request = RequestFactory().get(url + query)
            (tabs,) = get_tabs(request)
            self.assertEqual(tabs['models'], ['expenses.expenseclaim'])
            self.assertEqual([str(item['title']) for item in tabs['items'] if item['active'](request)], [active])

    def test_a_page_drawn_before_the_signing_does_not_drop_its_edits(self):
        # The page still had the fields the signing locked; the claim was signed
        # before it was saved.
        claim = self.signed_claim()

        response = self.client.post(
            reverse('admin:expenses_expenseclaim_change', args=[claim.pk]),
            self.change_form_data(claim, recipient_name='Rättat namn'),
        )

        self.assertContains(response, 'Kostnadsersättningen signerades medan sidan var öppen. Ladda om sidan.')
        claim.refresh_from_db()
        self.assertNotEqual(claim.recipient_name, 'Rättat namn')

    def test_paying_does_not_make_the_signed_pdf_stale(self):
        claim = self.signed_claim()
        before = state_digest(render_state(claim))

        self.confirm('mark_paid', [claim], paid_at=timezone.localdate().isoformat())

        claim.refresh_from_db()
        self.assertIsNotNone(claim.paid_at)
        self.assertEqual(state_digest(render_state(claim)), before)

    def test_the_list_hides_paid_claims_until_the_archive_is_chosen(self):
        self.signed_claim(recipient_name='Betald Person', paid_at=self.meeting)
        make_claim(self.member, recipient_name='Öppen Person')
        url = reverse('admin:expenses_expenseclaim_changelist')

        open_list = self.client.get(url)
        archive = self.client.get(url, {'archive': 'paid'})
        everything = self.client.get(url, {'archive': 'all'})

        self.assertContains(open_list, 'Öppen Person')
        self.assertNotContains(open_list, 'Betald Person')
        self.assertContains(archive, 'Betald Person')
        self.assertNotContains(archive, 'Öppen Person')
        self.assertContains(everything, 'Betald Person')
        self.assertContains(everything, 'Öppen Person')

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_a_paid_claim_keeps_its_signature(self, delay):
        claim = self.signed_claim(paid_at=self.meeting)

        self.step(claim, 'unsign')

        claim.refresh_from_db()
        self.assertEqual(claim.signature, self.signature)
        delay.assert_not_called()

    def test_an_unsigned_claim_cannot_be_paid(self):
        # The model rule; the database constraint follows in the next release,
        # once no running release can unsign a paid claim.
        claim = make_claim(self.member)
        claim.paid_at = self.meeting

        with self.assertRaises(ValidationError) as caught:
            claim.full_clean()
        self.assertIn('Bara en signerad kostnadsersättning kan markeras som betald.', caught.exception.messages)

    # The steps: stages, buttons, the step page, history and the member's mail

    def claims_in_every_stage(self):
        pending = make_claim(self.member, recipient_name='Väntande')
        rejected = make_claim(
            self.member,
            recipient_name='Nekad',
            status=ExpenseClaim.STATUS_REJECTED,
            reviewed_by=self.staff,
            reviewed_at=self.meeting,
            decision_note='Kvittot saknas.',
        )
        approved = make_claim(
            self.member,
            recipient_name='Godkänd',
            status=ExpenseClaim.STATUS_APPROVED,
            reviewed_by=self.staff,
            reviewed_at=self.meeting,
        )
        signed = self.signed_claim(recipient_name='Signerad')
        paid = self.signed_claim(recipient_name='Betald', paid_at=self.meeting)
        return {'pending': pending, 'rejected': rejected, 'approved': approved, 'signed': signed, 'paid': paid}

    def test_the_stage_and_its_database_filter_agree(self):
        claims = self.claims_in_every_stage()

        for stage, claim in claims.items():
            self.assertEqual(claim.stage, stage)
            matching = set(ExpenseClaim.objects.filter(ExpenseClaim.in_stages(stage)).values_list('pk', flat=True))
            self.assertEqual(matching, {claim.pk}, stage)

    def step_url(self, claim, name):
        return reverse('admin:expenses_expenseclaim_step', args=[claim.pk, name])

    def test_each_row_offers_only_the_next_forward_step(self):
        claims = self.claims_in_every_stage()

        response = self.client.get(reverse('admin:expenses_expenseclaim_changelist'), {'archive': 'all'})

        self.assertContains(response, self.step_url(claims['pending'], 'approve'))
        self.assertContains(response, self.step_url(claims['pending'], 'reject'))
        self.assertContains(response, self.step_url(claims['approved'], 'sign'))
        self.assertContains(response, self.step_url(claims['signed'], 'pay'))
        self.assertNotContains(response, self.step_url(claims['pending'], 'sign'))
        # Undoing is on the claim's own page, never one click from the list.
        for claim in claims.values():
            for undo in ('reset', 'unsign', 'unpay'):
                self.assertNotContains(response, self.step_url(claim, undo))

    def test_the_claim_page_offers_the_undo_step(self):
        claims = self.claims_in_every_stage()

        for stage, undo in (('rejected', 'reset'), ('signed', 'unsign'), ('paid', 'unpay')):
            response = self.client.get(reverse('admin:expenses_expenseclaim_change', args=[claims[stage].pk]))
            self.assertContains(response, self.step_url(claims[stage], undo))

    def test_a_reader_without_the_change_permission_gets_no_steps(self):
        reader = make_staff_member('workflow-reader', permissions=('view_expenseclaim',))
        claim = make_claim(self.member)
        self.client.force_login(reader, backend='members.backends.AuthBackend')

        listing = self.client.get(reverse('admin:expenses_expenseclaim_changelist'))
        page = self.client.get(self.step_url(claim, 'approve'))
        post = self.step(claim, 'approve', reviewed_at=self.meeting.isoformat())

        self.assertNotContains(listing, self.step_url(claim, 'approve'))
        self.assertEqual(page.status_code, 403)
        self.assertEqual(post.status_code, 403)
        claim.refresh_from_db()
        self.assertEqual(claim.status, ExpenseClaim.STATUS_PENDING)

    def test_a_step_asks_first_and_returns_to_the_list_it_came_from(self):
        claim = make_claim(self.member)
        back = reverse('admin:expenses_expenseclaim_changelist') + '?archive=all'
        query = '?' + urlencode({'next': back})

        page = self.client.get(self.step_url(claim, 'approve') + query)
        with patch('expenses.admin.generate_expense_pdf.delay'), self.captureOnCommitCallbacks(execute=True):
            response = self.step(claim, 'approve', query, reviewed_at=self.meeting.isoformat())

        self.assertContains(page, 'Beslutsdatum')
        self.assertRedirects(response, back, fetch_redirect_response=False)
        claim.refresh_from_db()
        self.assertEqual(claim.status, ExpenseClaim.STATUS_APPROVED)
        self.assertEqual(claim.reviewed_at, self.meeting)

    def test_a_step_does_not_return_to_another_site(self):
        claim = make_claim(self.member)
        query = '?' + urlencode({'next': 'https://evil.example/'})

        with patch('expenses.admin.generate_expense_pdf.delay'):
            response = self.step(claim, 'approve', query, reviewed_at=self.meeting.isoformat())

        self.assertRedirects(
            response,
            reverse('admin:expenses_expenseclaim_change', args=[claim.pk]),
            fetch_redirect_response=False,
        )

    def test_a_button_drawn_before_the_claim_moved_changes_nothing(self):
        claim = self.signed_claim()

        page = self.client.get(self.step_url(claim, 'approve'), follow=True)
        response = self.step(claim, 'reset')

        self.assertContains(page, 'inte väntade på beslut')
        self.assertEqual(response.status_code, 302)
        claim.refresh_from_db()
        self.assertEqual(claim.status, ExpenseClaim.STATUS_APPROVED)
        self.assertEqual(claim.signature, self.signature)

    def test_each_step_is_written_to_the_claims_history(self):
        claim = make_claim(self.member)

        with patch('expenses.admin.generate_expense_pdf.delay'), self.captureOnCommitCallbacks(execute=True):
            self.step(claim, 'reject', reviewed_at=self.meeting.isoformat(), decision_note='Kvittot saknas.')

        entry = LogEntry.objects.get(object_id=str(claim.pk))
        self.assertEqual(entry.user, self.staff)
        self.assertIn('Neka kostnadsersättningen', entry.change_message)

    def test_undoing_a_payment_moves_the_claim_out_of_the_archive(self):
        claim = self.signed_claim(paid_at=self.meeting)

        self.step(claim, 'unpay')

        claim.refresh_from_db()
        self.assertIsNone(claim.paid_at)
        self.assertEqual(claim.signature, self.signature)

    def test_the_reason_and_the_paid_date_are_not_edited_in_the_change_form(self):
        pending = make_claim(self.member)
        paid = self.signed_claim(paid_at=self.meeting, decision_note='Godkänt.')

        pending_page = self.client.get(reverse('admin:expenses_expenseclaim_change', args=[pending.pk]))
        paid_page = self.client.get(reverse('admin:expenses_expenseclaim_change', args=[paid.pk]))

        self.assertNotContains(pending_page, 'name="decision_note"')
        self.assertContains(paid_page, 'name="decision_note"')
        self.assertNotContains(paid_page, 'name="paid_at"')

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_the_member_is_mailed_the_decision_and_the_reason(self, _pdf):
        claim = make_claim(self.member)

        with (
            patch('expenses.emails.send_email_task.delay') as send,
            translation.override('en'),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.step(claim, 'reject', reviewed_at='2026-12-01', decision_note='Kvittot för taxin & bussen saknas.')

        send.assert_called_once()
        subject, body, _sender, recipients = send.call_args.args
        self.assertEqual(recipients, [self.member.email])
        self.assertEqual(subject, f'Din kostnadsersättning #{claim.pk} har nekats')
        self.assertIn('Styrelsen har nekat din kostnadsersättning.', body)
        self.assertIn('Kvittot för taxin & bussen saknas.', body)
        self.assertIn('1.12.2026', body)
        self.assertIn(reverse('expenses:detail', args=[claim.pk]), body)

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_a_bulk_decision_mails_each_member_once(self, _pdf):
        other = make_member('workflow-other')
        claims = [make_claim(self.member), make_claim(other)]

        with patch('expenses.emails.send_email_task.delay') as send, self.captureOnCommitCallbacks(execute=True):
            self.confirm('mark_approved', claims, reviewed_at=self.meeting.isoformat())

        self.assertEqual(
            sorted(call.args[3][0] for call in send.call_args_list), sorted([self.member.email, other.email])
        )
        self.assertTrue(all('har godkänts' in call.args[0] for call in send.call_args_list))

    def test_a_page_drawn_while_pending_does_not_wipe_a_later_reason(self):
        # The page was drawn while the claim waited, so it had no reason field;
        # the board decided before it was saved.
        claim = make_claim(
            self.member,
            status=ExpenseClaim.STATUS_APPROVED,
            reviewed_by=self.staff,
            reviewed_at=self.meeting,
            decision_note='Godkänt på mötet 1.12.',
        )
        data = self.change_form_data(claim, description='Tågbiljett, rättad')
        del data['decision_note']

        with patch('expenses.admin.generate_expense_pdf.delay'), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('admin:expenses_expenseclaim_change', args=[claim.pk]), data)

        self.assertEqual(response.status_code, 302)
        claim.refresh_from_db()
        self.assertEqual(claim.description, 'Tågbiljett, rättad')
        self.assertEqual(claim.decision_note, 'Godkänt på mötet 1.12.')

    def test_a_paid_claim_without_a_signature_shows_an_error_not_a_crash(self):
        # What the previous release's unsigning can leave behind during a deploy.
        claim = self.signed_claim(paid_at=self.meeting)
        ExpenseClaim.objects.filter(pk=claim.pk).update(signature=None, signed_by=None, treasurer_signature_date=None)
        claim.refresh_from_db()

        response = self.client.post(
            reverse('admin:expenses_expenseclaim_change', args=[claim.pk]),
            self.change_form_data(claim, description='Rättad'),
        )

        self.assertContains(response, 'Bara en signerad kostnadsersättning kan markeras som betald.')
        self.assertContains(response, self.step_url(claim, 'unpay'))

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_a_mail_that_cannot_be_built_keeps_the_decision_and_the_rest(self, pdf):
        # With the expenses pages switched off there is no claim page to link to.
        claims = [make_claim(self.member), make_claim(self.member)]

        with (
            patch('expenses.emails.reverse', side_effect=NoReverseMatch('expenses:detail')),
            patch('expenses.emails.send_email_task.delay') as send,
            self.assertLogs('date', level='ERROR'),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.confirm('mark_approved', claims, reviewed_at=self.meeting.isoformat())

        self.assertEqual(response.status_code, 302)
        send.assert_not_called()
        self.assertEqual(sorted(call.args[0] for call in pdf.call_args_list), sorted(claim.pk for claim in claims))
        for claim in claims:
            claim.refresh_from_db()
            self.assertEqual(claim.status, ExpenseClaim.STATUS_APPROVED)

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_no_decision_mail_without_an_address_or_for_a_reset(self, _pdf):
        silent = make_member('workflow-silent')
        silent.email = ''
        silent.save(update_fields=['email'])
        claim = make_claim(silent)
        decided = self.rejected_claim()

        with patch('expenses.emails.send_email_task.delay') as send, self.captureOnCommitCallbacks(execute=True):
            self.step(claim, 'approve', reviewed_at=self.meeting.isoformat())
            self.step(decided, 'reset')

        send.assert_not_called()

    # The change form

    def change_form_data(self, claim, **overrides):
        data = {
            'recipient_name': claim.recipient_name,
            'description': claim.description,
            'amount': '25.50',
            'payment_method': ExpenseClaim.PAYMENT_CASH,
            'bank_account': '',
            'status': claim.status,
            'reviewed_by': claim.reviewed_by_id or '',
            'reviewed_at': claim.reviewed_at.isoformat() if claim.reviewed_at else '',
            'decision_note': claim.decision_note,
            'paid_at': '',
            'receipts-TOTAL_FORMS': '0',
            'receipts-INITIAL_FORMS': '0',
            'receipts-MIN_NUM_FORMS': '0',
            'receipts-MAX_NUM_FORMS': '1000',
        }
        if claim.signature_id:
            for name in ExpenseClaimAdmin.SIGNED_CLAIM_LOCKED_FIELDS:
                del data[name]
        data.update(overrides)
        return data

    def rejected_claim(self):
        return make_claim(
            self.member,
            status=ExpenseClaim.STATUS_REJECTED,
            reviewed_by=self.staff,
            reviewed_at=self.meeting,
            decision_note='Kvittot saknas.',
        )

    def test_the_change_form_keeps_a_reason_on_a_rejection(self):
        claim = self.rejected_claim()

        form = ExpenseClaimAdminForm(instance=claim, data=self.change_form_data(claim, decision_note='  '))

        self.assertFalse(form.is_valid())
        self.assertIn('decision_note', form.errors)

    def test_the_change_form_corrects_the_reason(self):
        claim = self.rejected_claim()

        form = ExpenseClaimAdminForm(
            instance=claim, data=self.change_form_data(claim, decision_note='Kvittot för taxin saknas.')
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['decision_note'], 'Kvittot för taxin saknas.')

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_reset_clears_the_whole_decision(self, delay):
        claim = self.rejected_claim()

        with self.captureOnCommitCallbacks(execute=True):
            self.step(claim, 'reset')

        claim.refresh_from_db()
        self.assertEqual(claim.status, ExpenseClaim.STATUS_PENDING)
        self.assertIsNone(claim.reviewed_at)
        self.assertIsNone(claim.reviewed_by)
        self.assertEqual(claim.decision_note, '')
        delay.assert_called_once_with(claim.pk)

    def test_reset_skips_a_signed_claim(self):
        claim = self.signed_claim(decision_note='Godkänt på mötet.')

        self.step(claim, 'reset')

        claim.refresh_from_db()
        self.assertEqual(claim.status, ExpenseClaim.STATUS_APPROVED)
        self.assertEqual(claim.decision_note, 'Godkänt på mötet.')

    def test_a_reversed_rejection_is_decided_again_with_its_own_date_and_reason(self):
        claim = self.rejected_claim()
        with patch('expenses.admin.generate_expense_pdf.delay'), self.captureOnCommitCallbacks(execute=True):
            self.step(claim, 'reset')

        self.confirm('mark_approved', [claim], reviewed_at='2026-12-10', decision_note='')

        claim.refresh_from_db()
        self.assertEqual(claim.status, ExpenseClaim.STATUS_APPROVED)
        self.assertEqual(claim.reviewed_at, date(2026, 12, 10))
        self.assertEqual(claim.decision_note, '')

    @patch('expenses.admin.generate_expense_pdf.delay')
    def test_changing_only_the_reason_does_not_rebuild_the_pdf(self, delay):
        claim = self.signed_claim(decision_note='Godkänt på mötet.')

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse('admin:expenses_expenseclaim_change', args=[claim.pk]),
                {**self.change_form_data(claim), 'decision_note': 'Godkänt på styrelsemöte 12.'},
            )

        self.assertEqual(response.status_code, 302)
        claim.refresh_from_db()
        self.assertEqual(claim.decision_note, 'Godkänt på styrelsemöte 12.')
        delay.assert_not_called()

    # The signature size and preview

    def test_the_size_is_locked_once_the_signature_has_signed_a_claim(self):
        request = RequestFactory().get('/')
        request.user = self.staff
        model_admin = ExpenseSignatureAdmin(ExpenseSignature, admin.site)
        unused = make_signature(name='Oanvänd')

        self.assertNotIn('scale', model_admin.get_readonly_fields(request, unused))
        self.signed_claim()
        self.assertIn('scale', model_admin.get_readonly_fields(request, self.signature))

    def test_a_signature_size_other_than_100_is_part_of_the_pdf_state(self):
        # A worker of the release before sizes existed drew every signature at
        # 100 %: its PDF must not pass as current for a signature drawn larger.
        claim = self.signed_claim()
        at_100 = state_digest(render_state(claim))
        self.signature.scale = 150
        self.signature.save(update_fields=['scale'])

        claim = ExpenseClaim.objects.get(pk=claim.pk)
        self.assertNotEqual(state_digest(render_state(claim)), at_100)
        # At 100 % the state is the one built before sizes existed.
        self.assertNotIn('signature_scale', render_state(make_claim(self.member)))

    def test_the_signature_is_drawn_at_its_size(self):
        self.signature.scale = 150
        self.signature.save(update_fields=['scale'])

        with patch.object(canvas.Canvas, 'drawImage', autospec=True, side_effect=canvas.Canvas.drawImage) as draw:
            build_signature_preview(self.signature)

        heights = [call.kwargs.get('height') for call in draw.call_args_list]
        self.assertIn(SIGNATURE_HEIGHT * 1.5, heights)

    def test_the_preview_is_the_claim_form_with_the_signature(self):
        response = self.client.get(reverse('expenses:signature-preview', args=[self.signature.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        data = response.content
        self.assertEqual(len(page_images_of_size(data, (240, 90))), 1)
        self.assertIn('Skattmästarens underskrift:', PdfReader(io.BytesIO(data)).pages[0].extract_text())

    def test_the_preview_needs_the_signature_permission(self):
        self.client.force_login(make_staff_member('preview-photographer'), backend='members.backends.AuthBackend')

        response = self.client.get(reverse('expenses:signature-preview', args=[self.signature.pk]))

        self.assertEqual(response.status_code, 404)

    def test_the_signature_page_links_the_preview(self):
        response = self.client.get(reverse('admin:expenses_expensesignature_change', args=[self.signature.pk]))

        self.assertContains(response, reverse('expenses:signature-preview', args=[self.signature.pk]))

    # What the member sees

    def test_the_member_reads_why_the_claim_was_rejected(self):
        claim = make_claim(
            self.member,
            status=ExpenseClaim.STATUS_REJECTED,
            reviewed_by=self.staff,
            reviewed_at=self.meeting,
            decision_note='Kvittot saknas.',
        )
        self.client.force_login(self.member, backend='members.backends.AuthBackend')

        response = self.client.get(reverse('expenses:detail', args=[claim.pk]))

        self.assertContains(response, 'Styrelsen har nekat kostnadsersättningen.')
        self.assertContains(response, 'Kvittot saknas.')
        self.assertContains(response, self.meeting.strftime('%d.%m.%Y'))

    def test_the_member_sees_a_paid_claim_as_paid(self):
        claim = self.signed_claim(paid_at=self.meeting)
        self.client.force_login(self.member, backend='members.backends.AuthBackend')

        listing = self.client.get(reverse('expenses:list'))
        detail = self.client.get(reverse('expenses:detail', args=[claim.pk]))

        self.assertContains(listing, 'Betald')
        self.assertContains(detail, f'betalades ut {self.meeting:%d.%m.%Y}')

    # The board's mail

    def submit(self, **payload):
        # The mail task runs right away, retries included, as a worker would
        # after the commit.
        self.client.force_login(self.member, backend='members.backends.AuthBackend')
        with (
            patch('expenses.views.generate_expense_pdf.delay'),
            patch(
                'expenses.views.notify_board_of_claim.delay',
                side_effect=lambda *args: notify_board_of_claim.apply(args=args),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(reverse('expenses:create'), claim_payload(receipts=[png_upload()], **payload))
        return mail.outbox

    def test_a_new_claim_mails_the_board_with_its_pdf(self):
        [message] = self.submit(payment_method=ExpenseClaim.PAYMENT_BANK, bank_account='FI2112345600000785')

        claim = ExpenseClaim.objects.get(submitted_by=self.member)
        self.assertEqual(message.to, [settings.CONTENT_VARIABLES['ASSOCIATION_EMAIL']])
        self.assertEqual(message.subject, f'Ny kostnadsersättning #{claim.pk}: 25,50 EUR')
        self.assertIn(reverse('admin:expenses_expenseclaim_change', args=[claim.pk]), message.body)
        self.assertIn('Tågbiljett till styrelsemöte', message.body)
        self.assertIn('bifogad som PDF', message.body)
        # The account number travels in the form, not in the mail's text.
        self.assertNotIn('FI21', message.body)
        self.assertNotIn('&', message.body)
        [(filename, content, mimetype)] = message.attachments
        self.assertEqual((filename, mimetype), (f'kostnadsersattning-{claim.pk}.pdf', 'application/pdf'))
        reader = PdfReader(io.BytesIO(content))
        self.assertIn('FI21', reader.pages[0].extract_text())
        self.assertEqual(len(reader.pages), 2)

    def test_the_board_mail_is_swedish_whatever_the_member_browses_in(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = 'en'

        [message] = self.submit()

        self.assertTrue(message.subject.startswith('Ny kostnadsersättning'))
        self.assertIn('Betalningsmetod: Kontant', message.body)

    def test_a_failed_send_is_tried_again_with_the_form(self):
        send = EmailMessage.send
        failures = [SMTPServerDisconnected('Connection unexpectedly closed')] * 2

        def flaky(message, *args, **kwargs):
            if failures:
                raise failures.pop()
            return send(message, *args, **kwargs)

        with patch.object(EmailMessage, 'send', autospec=True, side_effect=flaky):
            [message] = self.submit()

        [(filename, _content, _mimetype)] = message.attachments
        self.assertTrue(filename.startswith('kostnadsersattning-'))

    def test_after_five_more_tries_the_board_gets_the_mail_without_the_form(self):
        with (
            patch('expenses.tasks._build_document', side_effect=RuntimeError('broken receipt')) as build,
            self.assertLogs('date', level='ERROR'),
        ):
            [message] = self.submit()

        self.assertEqual(build.call_count, 6)
        self.assertEqual(message.attachments, [])
        self.assertIn('kunde inte bifogas', message.body)

    def test_a_retry_the_broker_cannot_take_sends_the_mail_without_the_form_at_once(self):
        with (
            patch('expenses.tasks._build_document', side_effect=RuntimeError('broken receipt')) as build,
            patch.object(notify_board_of_claim, 'retry', side_effect=RuntimeError('broker down')),
            self.assertLogs('date', level='ERROR'),
        ):
            [message] = self.submit()

        self.assertEqual(build.call_count, 1)
        self.assertEqual(message.attachments, [])
        self.assertIn('kunde inte bifogas', message.body)

    def test_a_mail_server_that_stays_down_costs_only_the_mail(self):
        with (
            patch.object(EmailMessage, 'send', side_effect=SMTPServerDisconnected('down')) as send,
            self.assertLogs('date', level='ERROR') as logs,
        ):
            outbox = self.submit()

        self.assertEqual(outbox, [])
        # Six tries with the form, then the last resort without it.
        self.assertEqual(send.call_count, 7)
        self.assertTrue(ExpenseClaim.objects.filter(submitted_by=self.member).exists())
        self.assertTrue(any('Could not mail the board about expense claim' in line for line in logs.output))

    def test_receipts_too_large_to_mail_are_refused_with_what_to_change(self):
        self.client.force_login(self.member, backend='members.backends.AuthBackend')
        with patch('expenses.forms.MAX_MAILED_PDF_BYTES', FORM_PAGE_BYTES + IMAGE_PDF_BYTES + 100):
            response = self.client.post(
                reverse('expenses:create'), claim_payload(receipts=[png_upload(), pdf_upload()])
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'ryms i mejlet till styrelsen')
        self.assertContains(response, 'Förminska PDF-filerna eller skicka kvittona som bilder')
        self.assertFalse(ExpenseClaim.objects.filter(submitted_by=self.member).exists())

    def test_building_the_pdf_never_mails_the_board(self):
        claim = make_claim(self.member)

        generate_expense_pdf(claim.pk)

        self.assertEqual(mail.outbox, [])

    def test_a_mail_for_a_claim_deleted_meanwhile_is_dropped(self):
        claim = make_claim(self.member)
        claim_id = claim.pk
        claim.delete()

        with self.assertLogs('date', level='WARNING'):
            notify_board_of_claim(claim_id, 'https://example.org')

        self.assertEqual(mail.outbox, [])

    def test_a_claim_whose_tasks_cannot_be_queued_is_kept(self):
        self.client.force_login(self.member, backend='members.backends.AuthBackend')
        with (
            patch('expenses.views.generate_expense_pdf.delay', side_effect=RuntimeError('broker down')),
            patch('expenses.views.notify_board_of_claim.delay', side_effect=RuntimeError('broker down')),
            self.assertLogs('date', level='ERROR'),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(reverse('expenses:create'), claim_payload(receipts=[png_upload()]))

        claim = ExpenseClaim.objects.get(submitted_by=self.member)
        self.assertRedirects(response, reverse('expenses:detail', args=[claim.pk]))

    def test_no_board_mail_without_an_association_address(self):
        variables = {key: value for key, value in settings.CONTENT_VARIABLES.items() if key != 'ASSOCIATION_EMAIL'}
        with override_settings(CONTENT_VARIABLES=variables):
            outbox = self.submit()

        self.assertTrue(ExpenseClaim.objects.filter(submitted_by=self.member).exists())
        self.assertEqual(outbox, [])


class TreasurerRoleTests(TemporaryMediaMixin, TestCase):
    """Claims are the treasurer's, and only a superuser hands out that role."""

    @classmethod
    def setUpTestData(cls):
        # A board member who holds every expense permission, and may edit
        # members and groups, but not the treasurer's role.
        cls.board = make_member('role-board')
        cls.board.groups.add(Group.objects.get_or_create(name=settings.STAFF_GROUPS[0])[0])
        cls.board.user_permissions.add(
            *Permission.objects.filter(content_type__app_label='expenses'),
            *Permission.objects.filter(
                content_type__app_label__in=('members', 'auth'),
                codename__in=('view_member', 'change_member', 'view_group', 'add_group', 'change_group'),
            ),
        )
        cls.role = Group.objects.get(name=settings.EXPENSES_TREASURER_GROUP)
        cls.claim = make_claim(make_member('role-claimant'))
        cls.claim.pdf.save(f'kostnadsersattning-{cls.claim.pk}.pdf', ContentFile(pdf_bytes()), save=True)
        mark_pdf_current(cls.claim)

    def login(self, user):
        self.client.force_login(user, backend='members.backends.AuthBackend')

    def test_migrate_creates_the_role_with_the_expense_permissions(self):
        codenames = set(self.role.permissions.values_list('codename', flat=True))
        self.assertLessEqual(
            {'view_expenseclaim', 'change_expenseclaim', 'delete_expenseclaim', 'change_expensesignature'}, codenames
        )

    def test_expense_permissions_outside_the_role_grant_nothing(self):
        self.login(self.board)

        self.assertEqual(self.client.get(reverse('admin:expenses_expenseclaim_changelist')).status_code, 403)
        self.assertEqual(self.client.get(reverse('admin:expenses_expensesignature_changelist')).status_code, 403)
        self.assertEqual(self.client.get(reverse('expenses:pdf', args=[self.claim.pk])).status_code, 404)
        self.assertNotContains(self.client.get(reverse('admin:index')), 'Expense claims')
        self.assertFalse(Member.objects.get(pk=self.board.pk).has_module_perms('expenses'))

    def test_the_role_gives_the_treasurer_access(self):
        treasurer = make_member('role-treasurer')
        treasurer.groups.add(self.role)
        self.login(treasurer)

        self.assertEqual(self.client.get(reverse('admin:expenses_expenseclaim_changelist')).status_code, 200)
        self.assertEqual(self.client.get(reverse('expenses:pdf', args=[self.claim.pk])).status_code, 200)

    def save_member(self, editor, member, groups):
        """Save a member's admin form as `editor`, with the groups it posts."""
        model_admin = admin.site._registry[Member]
        request = RequestFactory().post('/')
        request.user = editor
        form_class = model_admin.get_form(request, member, change=True)
        data = {key: value for key, value in model_to_dict(member).items() if value is not None}
        data.update(membership_type=member.membership_type_id, groups=[group.pk for group in groups])
        form = form_class(data, instance=member)
        if not form.is_valid():
            return form
        saved = model_admin.save_form(request, form, change=True)
        model_admin.save_model(request, saved, form, change=True)
        model_admin.save_related(request, form, [], change=True)
        return form

    def test_a_member_editor_cannot_hand_out_the_role(self):
        member = make_member('role-candidate')

        form = self.save_member(self.board, member, [self.role])

        self.assertIn('groups', form.errors)
        self.assertFalse(member.groups.filter(pk=self.role.pk).exists())

    def test_a_treasurer_editing_their_own_page_keeps_the_role(self):
        # Another editor cannot change the treasurer at all; the treasurer may
        # edit their own page, whose form neither shows the role nor posts it.
        treasurer = self.board
        staff = Group.objects.get(name=settings.STAFF_GROUPS[0])
        treasurer.groups.add(self.role)

        form = self.save_member(treasurer, treasurer, [staff])

        self.assertFalse(form.errors)
        self.assertNotIn(self.role, form.fields['groups'].queryset)
        self.assertEqual(set(treasurer.groups.all()), {self.role, staff})

    def test_a_superuser_hands_out_the_role(self):
        member = make_member('role-chosen')
        superuser = Member.objects.create_superuser('role-superuser', 'pwd', email='role-superuser@example.com')

        form = self.save_member(superuser, member, [self.role])

        self.assertFalse(form.errors)
        self.assertTrue(member.groups.filter(pk=self.role.pk).exists())

    def test_a_group_editor_cannot_see_rename_or_recreate_the_role(self):
        self.login(self.board)

        changelist = self.client.get(reverse('admin:auth_group_changelist'))
        self.assertNotContains(changelist, settings.EXPENSES_TREASURER_GROUP)
        self.assertNotEqual(self.client.get(reverse('admin:auth_group_change', args=[self.role.pk])).status_code, 200)
        other = Group.objects.create(name='kassakommitté')
        self.role.delete()
        response = self.client.post(
            reverse('admin:auth_group_change', args=[other.pk]), {'name': settings.EXPENSES_TREASURER_GROUP}
        )
        self.assertContains(response, 'Bara en superanvändare kan skapa den här gruppen.')
        self.assertFalse(Group.objects.filter(name=settings.EXPENSES_TREASURER_GROUP).exists())

    def test_a_member_editor_cannot_take_over_the_treasurers_account(self):
        # Through the account, a new email, GitHub id, password or removed 2FA
        # would hand the editor the role without ever joining the group.
        from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
        from django_otp.plugins.otp_totp.models import TOTPDevice

        self.board.user_permissions.add(Permission.objects.get(codename='delete_member'))
        treasurer = make_member('role-account')
        treasurer.groups.add(self.role)
        TOTPDevice.objects.create(user=treasurer, name='phone', confirmed=True)
        self.login(self.board)
        change = reverse('admin:members_member_change', args=[treasurer.pk])
        changelist = reverse('admin:members_member_changelist')

        self.assertEqual(self.client.get(change).status_code, 200)
        self.assertEqual(self.client.post(change, {'email': 'editor@example.com'}).status_code, 403)
        password = reverse('admin:auth_user_password_change', args=[treasurer.pk])
        self.assertEqual(self.client.get(password).status_code, 403)
        for action in ('disable_two_factor', 'deactivate_user'):
            self.client.post(changelist, {'action': action, ACTION_CHECKBOX_NAME: [treasurer.pk]})
        self.assertEqual(
            self.client.post(
                changelist, {'action': 'delete_selected', ACTION_CHECKBOX_NAME: [treasurer.pk], 'post': 'yes'}
            ).status_code,
            403,
        )

        treasurer.refresh_from_db()
        self.assertEqual(treasurer.email, 'role-account@example.com')
        self.assertTrue(treasurer.is_active)
        self.assertTrue(TOTPDevice.objects.filter(user=treasurer).exists())

    def test_the_async_permission_check_follows_the_same_rule(self):
        from asgiref.sync import async_to_sync

        treasurer = make_member('role-async')
        treasurer.groups.add(self.role)

        self.assertFalse(async_to_sync(Member.objects.get(pk=self.board.pk).ahas_perm)('expenses.view_expenseclaim'))
        self.assertTrue(async_to_sync(Member.objects.get(pk=treasurer.pk).ahas_perm)('expenses.view_expenseclaim'))

    def test_the_admin_log_keeps_claims_from_readers_outside_the_role(self):
        # A log entry names the claim: its recipient and amount.
        from django.contrib.admin.models import CHANGE, LogEntry
        from django.contrib.contenttypes.models import ContentType

        LogEntry.objects.log_actions(self.board.pk, [self.claim], CHANGE, change_message='Godkänn', single_object=True)
        self.board.user_permissions.add(Permission.objects.get(codename='view_logentry'))
        self.login(self.board)

        response = self.client.get(reverse('admin:admin_logentry_changelist'))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, str(self.claim))
        self.assertFalse(
            response.context['cl']
            .queryset.filter(content_type=ContentType.objects.get_for_model(ExpenseClaim))
            .exists()
        )

    def test_a_renamed_role_must_stay_superuser_only(self):
        from .apps import check_treasurer_role_is_protected

        self.assertEqual(check_treasurer_role_is_protected(None), [])
        for change in ({'EXPENSES_TREASURER_GROUP': 'skattis'}, {'SUPERUSER_ONLY_GROUPS': 'skattmästare'}):
            with self.subTest(change), override_settings(**change):
                self.assertEqual([error.id for error in check_treasurer_role_is_protected(None)], ['expenses.E001'])

    def test_a_member_viewer_cannot_deactivate_members(self):
        from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME

        viewer = make_member('role-viewer')
        viewer.groups.add(Group.objects.get(name=settings.STAFF_GROUPS[0]))
        viewer.user_permissions.add(Permission.objects.get(codename='view_member'))
        member = make_member('role-target')
        self.login(viewer)

        self.client.post(
            reverse('admin:members_member_changelist'),
            {'action': 'deactivate_user', ACTION_CHECKBOX_NAME: [member.pk]},
        )

        member.refresh_from_db()
        self.assertTrue(member.is_active)

    def test_an_oauth_token_cannot_be_pointed_at_the_treasurer(self):
        # The MCP bridge acts as the token's user: a token re-pointed in the
        # admin would carry the editor into the role.
        from datetime import timedelta

        from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
        from django.utils import timezone
        from oauth2_provider.models import AccessToken

        self.board.user_permissions.add(
            *Permission.objects.filter(codename__in=['view_accesstoken', 'change_accesstoken'])
        )
        treasurer = make_member('role-oauth')
        treasurer.groups.add(self.role)
        token = AccessToken.objects.create(
            user=self.board, token='editor-token', expires=timezone.now() + timedelta(days=1), scope='read:expenses'
        )
        change = reverse('admin:oauth2_provider_accesstoken_change', args=[token.pk])
        self.login(self.board)

        self.assertEqual(self.client.get(change).status_code, 200)
        # The change form, valid as posted, with only the user changed.
        expires = timezone.localtime(token.expires)
        self.client.post(
            change,
            {
                'user': treasurer.pk,
                'token_checksum': token.token_checksum,
                'expires_0': expires.strftime('%Y-%m-%d'),
                'expires_1': expires.strftime('%H:%M:%S'),
                'scope': token.scope,
                'resource': '[]',
            },
        )
        token.refresh_from_db()
        self.assertEqual(token.user, self.board)
        # Revoking still works without the change permission.
        self.client.post(
            reverse('admin:oauth2_provider_accesstoken_changelist'),
            {'action': 'revoke_tokens', ACTION_CHECKBOX_NAME: [token.pk]},
        )
        self.assertFalse(AccessToken.objects.filter(pk=token.pk).exists())

    def paid_claim(self, member):
        claim = make_claim(
            member, status=ExpenseClaim.STATUS_APPROVED, reviewed_by=self.board, reviewed_at=timezone.localdate()
        )
        claim.signature = make_signature()
        claim.signed_by = self.board
        claim.treasurer_signature_date = timezone.localdate()
        claim.paid_at = timezone.localdate()
        claim.save(update_fields=['signature', 'signed_by', 'treasurer_signature_date', 'paid_at'])
        return claim

    def test_only_the_treasurer_deletes_a_paid_claim(self):
        claim = self.paid_claim(make_member('role-paid-owner'))
        delete = reverse('admin:expenses_expenseclaim_delete', args=[claim.pk])
        self.login(self.board)

        self.assertEqual(self.client.post(delete, {'post': 'yes'}).status_code, 403)
        self.assertTrue(ExpenseClaim.objects.filter(pk=claim.pk).exists())

        give_treasurer_role(self.board)
        self.client.post(delete, {'post': 'yes'})
        self.assertFalse(ExpenseClaim.objects.filter(pk=claim.pk).exists())

    def test_deleting_a_member_takes_their_claims_when_the_treasurer_does_it(self):
        # A board decision removes the member and their claims together; the
        # signed and paid ones may only go through the treasurer or a superuser.
        self.board.user_permissions.add(Permission.objects.get(codename='delete_member'))
        leaver = make_member('role-leaver')
        claim = self.paid_claim(leaver)
        claim.pdf.save(f'kostnadsersattning-{claim.pk}.pdf', ContentFile(pdf_bytes()), save=True)
        stored = [Path(settings.MEDIA_ROOT, name) for name in (claim.pdf.name, make_receipt(claim).file.name)]
        self.assertTrue(all(path.exists() for path in stored))
        delete = reverse('admin:members_member_delete', args=[leaver.pk])
        self.login(self.board)

        page = self.client.get(delete)
        self.assertIn(ExpenseClaim._meta.verbose_name, page.context['perms_lacking'])
        self.assertNotContains(page, str(claim))
        self.client.post(delete, {'post': 'yes'})
        self.assertTrue(Member.objects.filter(pk=leaver.pk).exists())

        give_treasurer_role(self.board)
        # django-cleanup removes the files once the deletion commits.
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(delete, {'post': 'yes'})
        self.assertFalse(Member.objects.filter(pk=leaver.pk).exists())
        self.assertFalse(ExpenseClaim.objects.filter(pk=claim.pk).exists())
        self.assertFalse(any(path.exists() for path in stored))
