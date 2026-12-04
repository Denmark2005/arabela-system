"""Front, side and back photos: matching a view to its front (gowns/view_fit.py), the design sharing them, the product page's Front / Side /
Back pictures, and the add_gown_views command."""
import re
import tempfile
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from PIL import Image, ImageDraw

from gowns import design_details, photos, view_fit
from gowns.management.commands.add_barongs import BARONGS as ADDED_BARONGS
from gowns.management.commands.add_bridesmaids import BRIDESMAIDS as ADDED_BRIDESMAIDS
from gowns.management.commands.add_dresses import DRESSES as ADDED_DRESSES
from gowns.management.commands.add_evening_gowns import EVENING_GOWNS as ADDED_EVENING_GOWNS
from gowns.management.commands.add_filipiniana import FILIPINIANAS as ADDED_FILIPINIANAS
from gowns.management.commands.add_gown_views import (
    BALL_GOWNS, BARONGS, BRIDESMAIDS, BY_THE_DRESS, DRESSES, EVENING_GOWNS, FILIPINIANAS, GUEST_GOWNS, KIDS_GOWNS, LONG_GOWNS, LUXURY_GOWNS, MOTHER_GOWNS,
    SUITS,
)
from gowns.management.commands.add_guest_gowns import GUEST_GOWNS as ADDED_GUEST_GOWNS
from gowns.management.commands.add_kids_gowns import KIDS_GOWNS as ADDED_KIDS_GOWNS
from gowns.management.commands.add_long_gowns import LONG_GOWNS as ADDED_LONG_GOWNS
from gowns.management.commands.add_luxury_gowns import LUXURY_GOWNS as ADDED_LUXURY_GOWNS
from gowns.models import Gown

IN_MEMORY = {**settings.STORAGES, "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"}}
COAT = "Coat Sequence Black, Green & Gray 1"


def picture(size, box, *, colour=(30, 30, 40), background=(255, 255, 255), line=False, hook=False, trim=None, fmt="JPEG"):
    """A studio photo: a jacket-like shape in `box` (left, top, right, bottom) on a plain background."""
    image = Image.new("RGB", size, background)
    draw = ImageDraw.Draw(image)
    left, top, right, bottom = box
    inset = (right - left) // 6
    shoulders = (bottom - top) // 6
    draw.polygon([(left + inset, top), (right - inset, top), (right, top + shoulders), (right - inset // 2, bottom), (left + inset // 2, bottom),
                  (left, top + shoulders)], fill=colour, outline=trim or colour)
    if trim:
        draw.line([((left + right) // 2, top), ((left + right) // 2, bottom)], fill=trim, width=4)
    if hook:                                        # a hanger hook just above the shoulders (its own small shape)
        draw.arc([(left + right) // 2 - 12, top - 40, (left + right) // 2 + 12, top - 16], 150, 30, fill=(60, 50, 40), width=5)
    if line:                                        # a faint stray line along the bottom edge
        draw.line([(0, size[1] - 2), (size[0], size[1] - 2)], fill=(215, 215, 215), width=2)
    out = BytesIO()
    image.save(out, fmt, quality=95) if fmt == "JPEG" else image.save(out, fmt)
    return out.getvalue()


FRONT = picture((600, 1000), (120, 200, 480, 780))


class FitToFrontTests(SimpleTestCase):
    def fitted(self, view, front=FRONT):
        return Image.open(BytesIO(view_fit.fit_to_front(view, front))).convert("RGB")

    def box(self, image):
        return view_fit.garment(image)[1]

    def height(self, image):
        box = self.box(image)
        return box[3] - box[1]

    def front_height(self, front=FRONT):
        """The front garment's height as the module measures it (the drawn 580, plus the hair of margin it adds around every outline)."""
        height = self.height(view_fit.open_photo(front))
        self.assertAlmostEqual(height, 580, delta=12)
        return height

    def test_the_view_gets_the_fronts_size_height_top_and_centre_on_white(self):
        view = picture((400, 700), (150, 40, 260, 690), background=(250, 250, 250), line=True)
        out = self.fitted(view)
        self.assertEqual(out.size, (600, 1000))
        left, top, right, bottom = self.box(out)
        front = self.box(view_fit.open_photo(FRONT))
        self.assertAlmostEqual(bottom - top, self.front_height(), delta=6)           # within 1% (the real suit photos: within 0.2%)
        self.assertAlmostEqual(top, front[1], delta=4)
        self.assertAlmostEqual((left + right) / 2, (front[0] + front[2]) / 2, delta=3)
        for corner in ((2, 2), (597, 2), (2, 997), (597, 997), (300, 996)):
            self.assertEqual(out.getpixel(corner), (255, 255, 255), corner)

    def test_the_view_keeps_its_own_shape(self):
        out = self.fitted(picture((600, 1000), (250, 100, 350, 900)))          # a narrow side view
        left, top, right, bottom = self.box(out)
        self.assertAlmostEqual((right - left) / (bottom - top), 100 / 800, delta=0.02)

    def test_a_white_garment_is_not_washed_out(self):
        front = picture((600, 1000), (120, 200, 480, 780), colour=(232, 228, 222), trim=(40, 40, 40))
        out = self.fitted(picture((600, 1000), (200, 100, 400, 900), colour=(232, 228, 222), trim=(40, 40, 40)), front)
        centre = out.getpixel((280, 500))
        self.assertLess(max(centre), 245, centre)

    def test_a_hanger_above_the_shoulders_stays(self):
        front = picture((600, 1000), (120, 200, 480, 780), hook=True)
        out = self.fitted(picture((600, 1000), (200, 200, 400, 780), hook=True), front)
        self.assertAlmostEqual(self.box(out)[1], self.box(view_fit.open_photo(front))[1], delta=4)
        self.assertLess(self.box(out)[1], 190)                                  # the hook is above the shoulders

    def test_a_pale_part_of_the_garment_on_a_clean_background_is_kept(self):
        image = Image.new("RGB", (600, 1000), (255, 255, 255))
        draw = ImageDraw.Draw(image)
        draw.rectangle((200, 200, 400, 780), fill=(120, 120, 120))
        draw.rectangle((401, 200, 460, 420), fill=(243, 242, 240))      # a white suit's shoulder: barely off white, on the outline
        data = BytesIO()
        image.save(data, "JPEG", quality=95)
        out = self.fitted(data.getvalue())
        left, top, right, bottom = self.box(out)
        self.assertAlmostEqual(right - left, 260, delta=12)
        self.assertLess(max(out.getpixel((right - 20, top + 60))), 250)

    def test_a_wide_view_beside_an_off_centre_front_is_moved_in_not_cut(self):
        front = picture((600, 1000), (240, 200, 590, 780))                  # the front sits to the right
        out = self.fitted(picture((600, 1000), (10, 200, 590, 780)), front)  # a train makes this view almost as wide as the picture
        left, _, right, _ = out.convert("L").point(lambda v: 255 if v < 128 else 0).getbbox()
        self.assertAlmostEqual(right - left, 580, delta=8)                   # all of it is there
        self.assertGreaterEqual(left, 0)
        self.assertLess(right, 599)

    def with_head(self, dress, head):
        """A dress in `dress` with a mannequin head in `head` just above it."""
        image = Image.new("RGB", (600, 1000), (255, 255, 255))
        draw = ImageDraw.Draw(image)
        draw.rectangle(dress, fill=(30, 30, 40))
        draw.rectangle(head, fill=(120, 100, 90))
        data = BytesIO()
        image.save(data, "PNG")
        return data.getvalue()

    def dress_rows(self, image):
        box = image.convert("L").point(lambda v: 255 if v < 60 else 0).getbbox()
        return box[1], box[3]

    def test_named_stretches_match_the_dress_when_only_the_view_has_a_head(self):
        view = self.with_head((200, 300, 400, 900), (270, 150, 330, 296))
        whole = Image.open(BytesIO(view_fit.fit_to_front(view, FRONT))).convert("RGB")
        top, bottom = self.dress_rows(whole)
        self.assertLess(bottom - top, 500)                                   # matching the whole figure shrinks the dress ...
        named = Image.open(BytesIO(view_fit.fit_to_front(view, FRONT, ((0.2, 0.78), (0.3, 0.9))))).convert("RGB")
        top, bottom = self.dress_rows(named)
        self.assertAlmostEqual(top, 200, delta=5)                            # ... naming the dress keeps it the front's size and place
        self.assertAlmostEqual(bottom, 780, delta=5)
        self.assertAlmostEqual(view_fit.garment(named)[1][1], 55, delta=8)   # with the head still above it

    def test_named_stretches_never_push_anything_off_the_picture(self):
        view = self.with_head((200, 100, 400, 700), (270, 702, 330, 960))     # a stand far below the dress
        out = Image.open(BytesIO(view_fit.fit_to_front(view, FRONT, ((0.2, 0.8), (0.1, 0.7))))).convert("RGB")
        left, top, right, bottom = out.convert("L").point(lambda v: 255 if v < 200 else 0).getbbox()
        self.assertGreaterEqual(top, 0)
        self.assertLess(bottom, 1000)
        self.assertAlmostEqual((bottom - top) / (right - left), 860 / 200, delta=0.12)          # nothing of it was cut away

    def test_a_see_through_png_becomes_white(self):
        image = Image.new("RGBA", (600, 1000), (0, 0, 0, 0))
        ImageDraw.Draw(image).rectangle((200, 150, 400, 850), fill=(20, 20, 20, 255))
        data = BytesIO()
        image.save(data, "PNG")
        out = self.fitted(data.getvalue())
        self.assertEqual(out.getpixel((2, 2)), (255, 255, 255))
        self.assertAlmostEqual(self.height(out), self.front_height(), delta=6)

    def test_a_photo_that_is_not_on_a_plain_background_is_refused_with_the_reason(self):
        with self.assertRaisesMessage(view_fit.CannotFit, "it isn't on a plain white background"):
            view_fit.fit_to_front(picture((600, 1000), (200, 100, 400, 900), background=(90, 120, 200)), FRONT)
        with self.assertRaisesMessage(view_fit.CannotFit, "the front photo isn't on a plain white background"):
            view_fit.fit_to_front(FRONT, picture((600, 1000), (200, 100, 400, 900), background=(90, 120, 200)))

    def test_an_unreadable_or_empty_picture_is_refused(self):
        with self.assertRaisesMessage(view_fit.CannotFit, "the picture couldn't be opened"):
            view_fit.fit_to_front(b"not a picture", FRONT)
        blank = BytesIO()
        Image.new("RGB", (600, 1000), (255, 255, 255)).save(blank, "JPEG")
        with self.assertRaisesMessage(view_fit.CannotFit, "no garment was found in it"):
            view_fit.fit_to_front(blank.getvalue(), FRONT)

    def test_a_huge_photo_is_brought_down_to_size(self):
        self.assertEqual(max(view_fit.open_photo(picture((3000, 4800), (900, 900, 2100, 3900))).size), view_fit.MAX_SIDE)
        self.assertEqual(view_fit.open_photo(picture((5200, 8000), (900, 900, 4100, 7000))).size, (1560, 2400))     # read reduced, then fitted

    def test_an_enormous_picture_is_not_opened(self):
        data = BytesIO()
        Image.new("L", (9000, 7000), 255).save(data, "PNG")                              # 63 million pixels in a small file
        with self.assertRaisesMessage(view_fit.CannotFit, "the picture is too large to work with"):
            view_fit.fit_to_front(data.getvalue(), FRONT)


def gown(name=COAT, *, size=Gown.Size.MEDIUM, number=1, category=Gown.Category.SUIT, front="", side="", back=""):
    return Gown.objects.create(gown_id=f"GV-{category[:4]}-{number:03d}", name=name, category=category, color_name="Black", color_code="BK",
                               size=size, rental_price=Decimal("1000"), status=Gown.Status.AVAILABLE,
                               photo_url=front, side_photo_url=side, back_photo_url=back)


class DesignPhotoTests(TestCase):
    def test_a_design_uses_the_first_photo_any_size_has_and_shares_changes_with_all(self):
        first = gown(number=1, side="https://p.test/side-old.jpg")
        second = gown(number=2, size=Gown.Size.LARGE, front="https://p.test/front.jpg", side="https://p.test/side-new.jpg")
        other = gown("Regular Collar Black 1", number=3)
        self.assertEqual(design_details.photos_of([second, first]),
                         {"photo_url": "https://p.test/front.jpg", "side_photo_url": "https://p.test/side-old.jpg", "back_photo_url": ""})
        self.assertEqual(design_details.share_photos(Gown.Category.SUIT, COAT, {"back_photo_url": "https://p.test/back.jpg"}), 2)
        self.assertEqual(set(Gown.objects.filter(name=COAT).values_list("back_photo_url", flat=True)), {"https://p.test/back.jpg"})
        other.refresh_from_db()
        self.assertEqual(other.back_photo_url, "")

    def test_reading_a_stored_photo(self):
        with override_settings(STORAGES=IN_MEMORY):
            name = default_storage.save("gown_photos/a b.jpg", ContentFile(b"photo bytes"))
            self.assertEqual(photos.read(default_storage.url(name)), b"photo bytes")
            with self.assertLogs("gowns.photos", level="WARNING"):
                self.assertIsNone(photos.read("/media/gown_photos/missing.jpg"))
        self.assertIsNone(photos.read(""))
        self.assertIsNone(photos.read("ftp://p.test/x.jpg"))


CLOUD = "https://res.cloudinary.com/demo/image/upload/v1/gown_photos/%s.jpg"


class ProductPageViewTests(TestCase):
    def page(self, unit):
        response = self.client.get(f"/collections/suit/products/{unit.slug}/")
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_front_side_and_back_with_their_small_pictures(self):
        unit = gown(front=CLOUD % "front", side=CLOUD % "side", back=CLOUD % "back")
        html = self.page(unit)
        self.assertIn('id="product-stage"', html)
        for key, label in (("front", "Front"), ("side", "Side"), ("back", "Back")):
            self.assertIn(f'data-view-button="{key}"', html)
            self.assertIn(f'aria-label="{label} view"', html)
            self.assertIn(f"f_auto,q_auto,c_limit,w_240/v1/gown_photos/{key}.jpg", html)          # the small picture
            self.assertIn(f"f_auto,q_auto,c_limit,w_1600/v1/gown_photos/{key}.jpg", html)         # the big one
        self.assertEqual(html.count('class="w-full h-full object-cover pv-view'), 3)
        self.assertEqual(len(re.findall(r'data-view-button="[a-z]+" aria-pressed="true"', html)), 1)      # one photo is the chosen one
        self.assertIn("document.getElementById('product-stage')", html)

    def test_the_views_come_from_any_size_of_the_design(self):
        shown = gown(number=1, front=CLOUD % "front")                                   # the page's representative has no side / back itself
        gown(number=2, size=Gown.Size.LARGE, front=CLOUD % "front", side=CLOUD % "side")
        html = self.page(shown)
        self.assertEqual(html.count("data-view-button="), 2)
        self.assertNotIn('data-view-button="back"', html)

    def test_a_gown_with_only_a_front_photo_looks_as_before(self):
        html = self.page(gown(front=CLOUD % "front"))
        self.assertNotIn("product-stage", html)
        self.assertNotIn("data-view-button", html)
        self.assertNotIn("pv-thumbs\"", html)
        self.assertIn('<img id="product-main-image"', html)

    def test_side_without_a_front_shows_no_switcher(self):
        html = self.page(gown(side=CLOUD % "side"))
        self.assertNotIn("data-view-button", html)


@override_settings(STORAGES=IN_MEMORY)
class AddGownViewsCommandTests(TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        front = default_storage.save("gown_photos/coat.jpg", ContentFile(FRONT))
        self.units = [gown(number=1, front=default_storage.url(front)), gown(number=2, size=Gown.Size.LARGE, front=default_storage.url(front))]
        number = SUITS.index(COAT) + 1
        self.suit = Path(self.folder.name) / f"Suit_{number:02d}"
        self.suit.mkdir()
        self.write(f"Suit_{number:02d}_Side.png", picture((400, 700), (160, 40, 240, 690), fmt="PNG"))
        self.write(f"Suit_{number:02d}_Back.png", picture((400, 700), (40, 40, 360, 690), fmt="PNG"))
        self.number = number

    def write(self, name, data):
        (self.suit / name).write_bytes(data)

    def run_command(self, *args):
        out = StringIO()
        call_command("add_gown_views", f"--folder={self.folder.name}", f"--design={COAT}", *args, stdout=out)
        return out.getvalue()

    def urls(self):
        return [(u.side_photo_url, u.back_photo_url) for u in Gown.objects.filter(name=COAT).order_by("id")]

    def stored(self, url):
        return view_fit.open_photo(photos.read(url))

    def test_the_views_are_matched_uploaded_and_set_on_every_size(self):
        out = self.run_command()
        self.assertIn("side and back uploaded to 2 gown(s)", out)
        first, second = self.urls()
        self.assertEqual(first, second)
        self.assertTrue(all(first))
        for url in first:
            image = self.stored(url)
            self.assertEqual(image.size, (600, 1000))
            box, front = view_fit.garment(image)[1], view_fit.garment(view_fit.open_photo(FRONT))[1]
            self.assertAlmostEqual(box[3] - box[1], front[3] - front[1], delta=6)
            self.assertAlmostEqual(box[1], front[1], delta=4)
        self.assertEqual({u.photo_url for u in Gown.objects.filter(name=COAT)}, {self.units[0].photo_url})   # the front is never changed

    def test_a_dry_run_saves_nothing_but_can_write_previews(self):
        preview = Path(self.folder.name) / "preview"
        out = self.run_command("--dry-run", f"--preview={preview}")
        self.assertIn("would upload the side and back to 2 gown(s)", out)
        self.assertIn("Nothing was saved (dry run).", out)
        self.assertEqual(self.urls(), [("", ""), ("", "")])
        self.assertEqual(sorted(p.name for p in preview.iterdir()), [f"Suit_{self.number:02d}_Back.jpg", f"Suit_{self.number:02d}_Side.jpg"])
        self.assertEqual(default_storage.listdir("gown_photos")[1], ["coat.jpg"])

    def test_running_again_skips_and_replace_uploads_anew(self):
        self.run_command()
        before = self.urls()
        self.assertIn("already has its side and back, skipped", self.run_command())
        self.assertEqual(self.urls(), before)
        self.run_command("--replace")
        self.assertNotEqual(self.urls(), before)

    def test_files_labelled_the_wrong_way_round_are_swapped(self):
        wide, narrow = picture((400, 700), (40, 40, 360, 690), fmt="PNG"), picture((400, 700), (160, 40, 240, 690), fmt="PNG")
        self.write(f"Suit_{self.number:02d}_Side.png", wide)
        self.write(f"Suit_{self.number:02d}_Back.png", narrow)
        self.assertIn("wrong way round", self.run_command())
        side, back = self.urls()[0]
        side_box, back_box = view_fit.garment(self.stored(side))[1], view_fit.garment(self.stored(back))[1]
        self.assertLess(side_box[2] - side_box[0], back_box[2] - back_box[0])

    def test_a_missing_picture_is_reported_and_the_other_one_still_goes(self):
        (self.suit / f"Suit_{self.number:02d}_Back.png").unlink()
        out = self.run_command()
        self.assertIn(f"no Back picture in Suit_{self.number:02d}", out)
        side, back = self.urls()[0]
        self.assertTrue(side)
        self.assertEqual(back, "")

    def test_the_live_database_with_pictures_kept_on_this_computer_is_refused(self):
        local_disk = {**settings.STORAGES, "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"}}
        with patch.dict(settings.DATABASES["default"], {"ENGINE": "django.db.backends.postgresql"}), override_settings(STORAGES=local_disk):
            with self.assertRaisesMessage(CommandError, "no CLOUDINARY_ settings"):
                call_command("add_gown_views", f"--folder={self.folder.name}", f"--design={COAT}", stdout=StringIO())
        self.assertEqual(self.urls(), [("", ""), ("", "")])

    def test_an_unknown_name_stops_with_the_list(self):
        with self.assertRaisesMessage(CommandError, "Not one of the 23 suits: Nothing 1"):
            call_command("add_gown_views", f"--folder={self.folder.name}", "--design=Nothing 1", stdout=StringIO())
        with self.assertRaisesMessage(CommandError, "There is no folder"):
            call_command("add_gown_views", "--folder=Z:/nowhere", stdout=StringIO())

    def test_wedding_gowns_are_matched_by_number_and_a_wide_side_is_not_swapped(self):
        front = default_storage.url(default_storage.save("gown_photos/wed.jpg", ContentFile(FRONT)))
        for number, size in ((1, Gown.Size.MEDIUM), (2, Gown.Size.LARGE)):
            gown("Wedding Gown 7", number=number, size=size, category=Gown.Category.WEDDING_GOWN, front=front)
        folder = Path(self.folder.name) / "Gown_07"
        folder.mkdir()
        (folder / "Gown_07_Side.png").write_bytes(picture((400, 700), (40, 40, 360, 690), fmt="PNG"))      # a train: wider than the back
        (folder / "Gown_07_Back.png").write_bytes(picture((400, 700), (160, 40, 240, 690), fmt="PNG"))
        out = StringIO()
        call_command("add_gown_views", "--wedding", f"--folder={self.folder.name}", "--design=wedding gown 7", stdout=out)
        self.assertIn("Wedding Gown 7: side and back uploaded to 2 gown(s)", out.getvalue())
        self.assertIn("1 wedding gown design(s) got side/back photos", out.getvalue())
        self.assertNotIn("wrong way round", out.getvalue())
        sides = set(Gown.objects.filter(name="Wedding Gown 7").values_list("side_photo_url", "back_photo_url"))
        self.assertEqual(len(sides), 1)
        side, back = sides.pop()
        side_box, back_box = view_fit.garment(self.stored(side))[1], view_fit.garment(self.stored(back))[1]
        self.assertGreater(side_box[2] - side_box[0], back_box[2] - back_box[0])
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_mother_gowns_follow_the_order_of_their_names_and_three_are_matched_by_the_dress(self):
        self.assertEqual(len(MOTHER_GOWNS), 30)
        self.assertEqual(list(MOTHER_GOWNS), sorted(MOTHER_GOWNS))
        self.assertTrue(set(BY_THE_DRESS) <= set(MOTHER_GOWNS) | set(FILIPINIANAS))
        self.assertEqual((MOTHER_GOWNS[0], MOTHER_GOWNS[25], MOTHER_GOWNS[29]),
                         ("Beige Mother Gown 1", "Rose Gold Mother Gown 2", "Silver Mother Gown 4"))
        front = default_storage.url(default_storage.save("gown_photos/mother.jpg", ContentFile(FRONT)))
        for number, name in enumerate(("Beige Mother Gown 1", "Rose Gold Mother Gown 2"), start=1):
            gown(name, number=number, category=Gown.Category.MOTHER_GOWN, front=front)
        for folder_number in (1, 26):
            folder = Path(self.folder.name) / f"Mother_Gown_{folder_number:02d}"
            folder.mkdir()
            for view in ("Side", "Back"):
                (folder / f"Mother_Gown_{folder_number:02d}_{view}.png").write_bytes(picture((400, 700), (120, 40, 280, 690), fmt="PNG"))
        out = StringIO()
        with patch("gowns.view_fit.fit_to_front", wraps=view_fit.fit_to_front) as fit:
            call_command("add_gown_views", "--mother", f"--folder={self.folder.name}", "--design=Beige Mother Gown 1",
                         "--design=Rose Gold Mother Gown 2", stdout=out)
        self.assertIn("2 mother gown design(s) got side/back photos", out.getvalue())
        spans = [call.args[2] for call in fit.call_args_list]
        self.assertEqual(spans, [None, None, BY_THE_DRESS["Rose Gold Mother Gown 2"]["side"], BY_THE_DRESS["Rose Gold Mother Gown 2"]["back"]])
        for unit in Gown.objects.filter(category=Gown.Category.MOTHER_GOWN):
            self.assertTrue(unit.side_photo_url and unit.back_photo_url, unit.name)
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_ball_gowns_follow_the_order_of_their_names_and_a_missing_side_still_gets_the_back(self):
        self.assertEqual(len(BALL_GOWNS), 50)
        self.assertEqual(list(BALL_GOWNS), sorted(BALL_GOWNS))
        self.assertEqual((BALL_GOWNS[0], BALL_GOWNS[-1]), ("Beige Ball Gown Tulle 1", "Yellow and Black Ball Gown Tulle 1"))
        number = BALL_GOWNS.index("Pink Ball Gown Tulle 3") + 1
        front = default_storage.url(default_storage.save("gown_photos/ball.jpg", ContentFile(FRONT)))
        gown("Pink Ball Gown Tulle 3", number=1, category=Gown.Category.BALL_GOWN_TULLE, front=front)
        folder = Path(self.folder.name) / f"Ball_Gown_{number:02d}"
        folder.mkdir()
        (folder / "name.txt").write_text("Pink Ball Gown Tulle 3", encoding="utf-8")
        (folder / f"Ball_Gown_{number:02d}_Back.png").write_bytes(picture((400, 700), (120, 40, 280, 690), fmt="PNG"))
        out = StringIO()
        call_command("add_gown_views", "--ball", f"--folder={self.folder.name}", "--design=Pink Ball Gown Tulle 3", stdout=out)
        self.assertIn(f"no Side picture in Ball_Gown_{number:02d}", out.getvalue())
        self.assertIn("1 ball gown design(s) got side/back photos", out.getvalue())
        unit = Gown.objects.get(name="Pink Ball Gown Tulle 3")
        self.assertEqual(unit.side_photo_url, "")
        self.assertTrue(unit.back_photo_url)
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_filipinianas_follow_the_numbering_of_their_pictures_and_two_stands_are_matched_by_the_dress(self):
        self.assertEqual(len(FILIPINIANAS), 30)
        self.assertEqual((FILIPINIANAS[0], FILIPINIANAS[9], FILIPINIANAS[12], FILIPINIANAS[14], FILIPINIANAS[29]),
                         ("Beige Filipiniana 1", "Black and Beige Filipiniana 1", "Black Filipiniana 1", "Black Filipiniana 3", "Silver Filipiniana 2"))
        self.assertEqual(sorted(FILIPINIANAS), sorted(row[0] for row in ADDED_FILIPINIANAS))    # the same names the catalog was built with
        front = default_storage.url(default_storage.save("gown_photos/filipiniana.jpg", ContentFile(FRONT)))
        names = ("Beige Filipiniana 1", "Black Filipiniana 3")
        for number, name in enumerate(names, start=1):
            gown(name, number=number, category=Gown.Category.FILIPINIANA, front=front)
            stem = f"Filipiniana_{FILIPINIANAS.index(name) + 1:02d}"
            folder = Path(self.folder.name) / stem
            folder.mkdir()
            for view in ("Side", "Back"):
                (folder / f"{stem}_{view}.png").write_bytes(picture((400, 700), (120, 40, 280, 690), fmt="PNG"))
        out = StringIO()
        with patch("gowns.view_fit.fit_to_front", wraps=view_fit.fit_to_front) as fit:
            call_command("add_gown_views", "--filipiniana", f"--folder={self.folder.name}", *(f"--design={n}" for n in names), stdout=out)
        self.assertIn("2 filipiniana design(s) got side/back photos", out.getvalue())
        spans = [call.args[2] for call in fit.call_args_list]
        self.assertEqual(spans, [None, None, BY_THE_DRESS["Black Filipiniana 3"]["side"], BY_THE_DRESS["Black Filipiniana 3"]["back"]])
        for unit in Gown.objects.filter(category=Gown.Category.FILIPINIANA):
            self.assertTrue(unit.side_photo_url and unit.back_photo_url, unit.name)
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_evening_gowns_follow_the_order_of_their_names_and_one_without_pictures_is_left_alone(self):
        self.assertEqual(len(EVENING_GOWNS), 25)
        self.assertEqual(list(EVENING_GOWNS), sorted(EVENING_GOWNS))
        self.assertEqual((EVENING_GOWNS[0], EVENING_GOWNS[14], EVENING_GOWNS[24]),
                         ("Black Evening Gown 1", "Emerald Green Evening Gown 1", "White Evening Gown 4"))
        self.assertEqual(sorted(EVENING_GOWNS), sorted(row[0] for row in ADDED_EVENING_GOWNS))     # the same names the catalog was built with
        front = default_storage.url(default_storage.save("gown_photos/evening.jpg", ContentFile(FRONT)))
        for number, name in enumerate(("Black Evening Gown 1", "Emerald Green Evening Gown 1"), start=1):
            gown(name, number=number, category=Gown.Category.EVENING_GOWN, front=front)
        folder = Path(self.folder.name) / "Evening_Gown_01"
        folder.mkdir()
        for view in ("Side", "Back"):
            (folder / f"Evening_Gown_01_{view}.png").write_bytes(picture((400, 700), (120, 40, 280, 690), fmt="PNG"))
        out = StringIO()
        call_command("add_gown_views", "--evening", f"--folder={self.folder.name}", "--design=Black Evening Gown 1",
                     "--design=Emerald Green Evening Gown 1", stdout=out)
        self.assertIn("Emerald Green Evening Gown 1: no Side picture in Evening_Gown_15", out.getvalue())
        self.assertIn("1 evening gown design(s) got side/back photos; 1 left as they were.", out.getvalue())
        done = Gown.objects.get(name="Black Evening Gown 1")
        self.assertTrue(done.side_photo_url and done.back_photo_url)
        other = Gown.objects.get(name="Emerald Green Evening Gown 1")
        self.assertEqual((other.side_photo_url, other.back_photo_url), ("", ""))
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_long_gowns_follow_the_numbering_of_their_pictures_and_one_without_pictures_is_left_alone(self):
        self.assertEqual(len(LONG_GOWNS), 25)
        self.assertEqual((LONG_GOWNS[0], LONG_GOWNS[1], LONG_GOWNS[21], LONG_GOWNS[24]),
                         ("Black and White Long Gown 1", "Black Long Gown 1", "Silver Long Gown 4", "White Long Gown 3"))
        self.assertEqual(sorted(LONG_GOWNS), sorted(row[0] for row in ADDED_LONG_GOWNS))           # the same names the catalog was built with
        front = default_storage.url(default_storage.save("gown_photos/long.jpg", ContentFile(FRONT)))
        for number, name in enumerate(("Black and White Long Gown 1", "Silver Long Gown 4"), start=1):
            gown(name, number=number, category=Gown.Category.LONG_GOWN, front=front)
        folder = Path(self.folder.name) / "Long_Gown_01"
        folder.mkdir()
        for view in ("Side", "Back"):
            (folder / f"Long_Gown_01_{view}.png").write_bytes(picture((400, 700), (120, 40, 280, 690), fmt="PNG"))
        out = StringIO()
        call_command("add_gown_views", "--long", f"--folder={self.folder.name}", "--design=Black and White Long Gown 1",
                     "--design=Silver Long Gown 4", stdout=out)
        self.assertIn("Silver Long Gown 4: no Side picture in Long_Gown_22", out.getvalue())
        self.assertIn("1 long gown design(s) got side/back photos; 1 left as they were.", out.getvalue())
        done = Gown.objects.get(name="Black and White Long Gown 1")
        self.assertTrue(done.side_photo_url and done.back_photo_url)
        other = Gown.objects.get(name="Silver Long Gown 4")
        self.assertEqual((other.side_photo_url, other.back_photo_url), ("", ""))
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_luxury_gowns_follow_the_numbering_of_their_pictures_and_fill_every_size(self):
        self.assertEqual(len(LUXURY_GOWNS), 21)
        self.assertEqual((LUXURY_GOWNS[0], LUXURY_GOWNS[1], LUXURY_GOWNS[15], LUXURY_GOWNS[16], LUXURY_GOWNS[20]),
                         ("Black and Red Luxury Gown 1", "Black Luxury Gown 1", "Red and Gold Luxury Gown 1", "Red Luxury Gown 1",
                          "Silver Luxury Gown 2"))
        self.assertEqual(sorted(LUXURY_GOWNS), sorted(row[0] for row in ADDED_LUXURY_GOWNS))       # the same names the catalog was built with
        front = default_storage.url(default_storage.save("gown_photos/luxury.jpg", ContentFile(FRONT)))
        for number, size in ((1, Gown.Size.LARGE), (2, Gown.Size.EXTRA_LARGE)):
            gown("Red Luxury Gown 1", number=number, size=size, category=Gown.Category.LUXURY_GOWN, front=front)
        folder = Path(self.folder.name) / "Luxury_Gown_17"
        folder.mkdir()
        for view in ("Side", "Back"):
            (folder / f"Luxury_Gown_17_{view}.png").write_bytes(picture((400, 700), (120, 40, 280, 690), fmt="PNG"))
        out = StringIO()
        call_command("add_gown_views", "--luxury", f"--folder={self.folder.name}", "--design=Red Luxury Gown 1", stdout=out)
        self.assertIn("Red Luxury Gown 1: side and back uploaded to 2 gown(s)", out.getvalue())
        self.assertIn("1 luxury gown design(s) got side/back photos", out.getvalue())
        views = set(Gown.objects.filter(name="Red Luxury Gown 1").values_list("side_photo_url", "back_photo_url"))
        self.assertEqual(len(views), 1)
        self.assertTrue(all(views.pop()))
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_barongs_follow_the_numbering_of_their_pictures_and_swapped_files_are_put_right(self):
        self.assertEqual(sorted(BARONGS), sorted(row[0] for row in ADDED_BARONGS))                 # the same names the catalog was built with
        self.assertEqual((BARONGS[0], BARONGS[4], BARONGS[5], BARONGS[6]),
                         ("Beige Barong 2", "White & Light Blue Barong 1", "Beige Barong 1", "Beige Barong 3"))
        front = default_storage.url(default_storage.save("gown_photos/barong.jpg", ContentFile(FRONT)))
        for number, name in enumerate(("Beige Barong 2", "Beige Barong 1"), start=1):
            gown(name, number=number, category=Gown.Category.BARONG, front=front)
        folder = Path(self.folder.name) / "Barong_01"
        folder.mkdir()
        (folder / "Barong_01_Side.png").write_bytes(picture((400, 700), (40, 40, 360, 690), fmt="PNG"))       # wider than the back: swapped
        (folder / "Barong_01_Back.png").write_bytes(picture((400, 700), (160, 40, 240, 690), fmt="PNG"))
        out = StringIO()
        call_command("add_gown_views", "--barong", f"--folder={self.folder.name}", "--design=Beige Barong 2", "--design=Beige Barong 1",
                     stdout=out)
        self.assertIn("wrong way round", out.getvalue())
        self.assertIn("Beige Barong 1: no Side picture in Barong_06", out.getvalue())
        self.assertIn("1 barong design(s) got side/back photos; 1 left as they were.", out.getvalue())
        done = Gown.objects.get(name="Beige Barong 2")
        side, back = (view_fit.garment(self.stored(url))[1] for url in (done.side_photo_url, done.back_photo_url))
        self.assertLess(side[2] - side[0], back[2] - back[0])
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_dresses_follow_the_order_of_their_names_and_one_without_pictures_is_left_alone(self):
        self.assertEqual(list(DRESSES), sorted(DRESSES))
        self.assertEqual(sorted(DRESSES), sorted(row[0] for row in ADDED_DRESSES))                 # the same names the catalog was built with
        self.assertEqual((DRESSES[0], DRESSES[8]), ("Beige Dress 1", "Yellow Dress 1"))
        front = default_storage.url(default_storage.save("gown_photos/dress.jpg", ContentFile(FRONT)))
        for number, size in ((1, Gown.Size.LARGE), (2, Gown.Size.EXTRA_LARGE)):
            gown("Beige Dress 1", number=number, size=size, category=Gown.Category.DRESSES, front=front)
        gown("Yellow Dress 1", number=3, category=Gown.Category.DRESSES, front=front)
        folder = Path(self.folder.name) / "Dress_01"
        folder.mkdir()
        for view in ("Side", "Back"):
            (folder / f"Dress_01_{view}.png").write_bytes(picture((400, 700), (120, 40, 280, 690), fmt="PNG"))
        out = StringIO()
        call_command("add_gown_views", "--dresses", f"--folder={self.folder.name}", "--design=Beige Dress 1", "--design=Yellow Dress 1",
                     stdout=out)
        self.assertIn("Beige Dress 1: side and back uploaded to 2 gown(s)", out.getvalue())
        self.assertIn("Yellow Dress 1: no Side picture in Dress_09", out.getvalue())
        self.assertIn("1 dress design(s) got side/back photos; 1 left as they were.", out.getvalue())
        self.assertEqual(Gown.objects.get(name="Yellow Dress 1").side_photo_url, "")
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_guest_gowns_follow_the_order_of_their_names_and_one_without_pictures_is_left_alone(self):
        self.assertEqual(len(GUEST_GOWNS), 17)
        self.assertEqual(list(GUEST_GOWNS), sorted(GUEST_GOWNS))
        self.assertEqual(sorted(GUEST_GOWNS), sorted(row[0] for row in ADDED_GUEST_GOWNS))         # the same names the catalog was built with
        self.assertEqual((GUEST_GOWNS[0], GUEST_GOWNS[10], GUEST_GOWNS[16]),
                         ("Blue Guest Gown 1", "Rose Gold Guest Gown 1", "Slate Blue Guest Gown 2"))
        front = default_storage.url(default_storage.save("gown_photos/guest.jpg", ContentFile(FRONT)))
        for number, size in ((1, Gown.Size.LARGE), (2, Gown.Size.EXTRA_LARGE)):
            gown("Blue Guest Gown 1", number=number, size=size, category=Gown.Category.GUEST_GOWN, front=front)
        gown("Rose Gold Guest Gown 1", number=3, category=Gown.Category.GUEST_GOWN, front=front)
        folder = Path(self.folder.name) / "Guest_Gown_01"
        folder.mkdir()
        for view in ("Side", "Back"):
            (folder / f"Guest_Gown_01_{view}.png").write_bytes(picture((400, 700), (120, 40, 280, 690), fmt="PNG"))
        out = StringIO()
        call_command("add_gown_views", "--guest", f"--folder={self.folder.name}", "--design=Blue Guest Gown 1",
                     "--design=Rose Gold Guest Gown 1", stdout=out)
        self.assertIn("Blue Guest Gown 1: side and back uploaded to 2 gown(s)", out.getvalue())
        self.assertIn("Rose Gold Guest Gown 1: no Side picture in Guest_Gown_11", out.getvalue())
        self.assertIn("1 guest gown design(s) got side/back photos; 1 left as they were.", out.getvalue())
        self.assertEqual(Gown.objects.get(name="Rose Gold Guest Gown 1").side_photo_url, "")
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_bridesmaid_dresses_follow_the_numbering_of_their_pictures_and_one_without_pictures_is_left_alone(self):
        self.assertEqual(sorted(BRIDESMAIDS), sorted(row[0] for row in ADDED_BRIDESMAIDS))         # the same names the catalog was built with
        self.assertEqual((BRIDESMAIDS[0], BRIDESMAIDS[8], BRIDESMAIDS[12], BRIDESMAIDS[13], BRIDESMAIDS[14]),
                         ("Black Bridesmaid Dress 1", "Dusty Blue Bridesmaid Dress 1", "White Bridesmaid Dress 2", "Black Bridesmaid Dress 4",
                          "Dusty Blue Bridesmaid Dress 2"))
        front = default_storage.url(default_storage.save("gown_photos/maid.jpg", ContentFile(FRONT)))
        for number, size in ((1, Gown.Size.LARGE), (2, Gown.Size.EXTRA_LARGE)):
            gown("Black Bridesmaid Dress 1", number=number, size=size, category=Gown.Category.BRIDESMAID_DRESSES, front=front)
        gown("Black Bridesmaid Dress 4", number=3, category=Gown.Category.BRIDESMAID_DRESSES, front=front)
        folder = Path(self.folder.name) / "Bridesmaid_Gown_01"
        folder.mkdir()
        for view in ("Side", "Back"):
            (folder / f"Bridesmaid_Gown_01_{view}.png").write_bytes(picture((400, 700), (120, 40, 280, 690), fmt="PNG"))
        out = StringIO()
        call_command("add_gown_views", "--bridesmaid", f"--folder={self.folder.name}", "--design=Black Bridesmaid Dress 1",
                     "--design=Black Bridesmaid Dress 4", stdout=out)
        self.assertIn("Black Bridesmaid Dress 1: side and back uploaded to 2 gown(s)", out.getvalue())
        self.assertIn("Black Bridesmaid Dress 4: no Side picture in Bridesmaid_Gown_14", out.getvalue())
        self.assertIn("1 bridesmaid dress design(s) got side/back photos; 1 left as they were.", out.getvalue())
        self.assertEqual(Gown.objects.get(name="Black Bridesmaid Dress 4").side_photo_url, "")
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_kids_gowns_follow_the_numbering_of_their_pictures_and_fill_every_size(self):
        self.assertEqual(len(KIDS_GOWNS), 33)
        self.assertEqual((KIDS_GOWNS[0], KIDS_GOWNS[9], KIDS_GOWNS[11], KIDS_GOWNS[20], KIDS_GOWNS[32]),
                         ("Blue Kids Gown 1", "Pink and Blue Kids Gown 1", "Pink Kids Gown 1", "Pink Kids Gown 10", "Yellow Kids Gown 2"))
        self.assertEqual(sorted(KIDS_GOWNS), sorted(row[0] for row in ADDED_KIDS_GOWNS))        # the same names the catalog was built with
        number = KIDS_GOWNS.index("Pink Kids Gown 10") + 1
        front = default_storage.url(default_storage.save("gown_photos/kids.jpg", ContentFile(FRONT)))
        for unit, size in ((1, Gown.Size.SMALL), (2, Gown.Size.MEDIUM)):
            gown("Pink Kids Gown 10", number=unit, size=size, category=Gown.Category.KIDS_GOWN, front=front)
        folder = Path(self.folder.name) / f"Kids_Gown_{number:02d}"
        folder.mkdir()
        for view in ("Side", "Back"):
            (folder / f"Kids_Gown_{number:02d}_{view}.png").write_bytes(picture((400, 700), (120, 40, 280, 690), fmt="PNG"))
        out = StringIO()
        call_command("add_gown_views", "--kids", f"--folder={self.folder.name}", "--design=pink kids gown 10", stdout=out)
        self.assertIn("Pink Kids Gown 10: side and back uploaded to 2 gown(s)", out.getvalue())
        self.assertIn("1 kids gown design(s) got side/back photos", out.getvalue())
        pictures = set(Gown.objects.filter(category=Gown.Category.KIDS_GOWN).values_list("side_photo_url", "back_photo_url"))
        self.assertEqual(len(pictures), 1)
        self.assertTrue(all(pictures.pop()))
        self.assertEqual(self.urls(), [("", ""), ("", "")])                                                 # the suit was left alone

    def test_wedding_gowns_without_pictures_or_listings_are_left_as_they_were(self):
        gown("Wedding Gown 19", number=1, category=Gown.Category.WEDDING_GOWN, front="https://p.test/front.jpg")
        out = StringIO()
        with patch("gowns.photos.read", return_value=FRONT):
            call_command("add_gown_views", "--wedding", f"--folder={self.folder.name}", stdout=out)
        self.assertIn("Wedding Gown 19: no Side picture in Gown_19", out.getvalue())
        self.assertIn("Wedding Gown 1: no gown with this name in the Wedding Gown category, skipped", out.getvalue())
        self.assertIn("0 wedding gown design(s) got side/back photos; 28 left as they were.", out.getvalue())
        with self.assertRaisesMessage(CommandError, "Not one of the 23 suits: Wedding Gown 7"):
            call_command("add_gown_views", f"--folder={self.folder.name}", "--design=Wedding Gown 7", stdout=StringIO())

    def test_an_unreadable_front_skips_the_design(self):
        Gown.objects.filter(name=COAT).update(photo_url="/media/gown_photos/gone.jpg")
        with self.assertLogs("gowns.photos", level="WARNING"):
            self.assertIn("its front photo couldn't be read just now, skipped", self.run_command())
        self.assertEqual(self.urls(), [("", ""), ("", "")])
