"""python live.py add_gown_views --design "Coat Sequence Black, Green & Gray 1"
python live.py add_gown_views --wedding
python live.py add_gown_views --mother
python live.py add_gown_views --ball
python live.py add_gown_views --kids
python live.py add_gown_views --filipiniana
python live.py add_gown_views --evening
python live.py add_gown_views --long
python live.py add_gown_views --luxury
python live.py add_gown_views --barong
python live.py add_gown_views --dresses
python live.py add_gown_views --guest
python live.py add_gown_views --bridesmaid

Gives gowns their side and back photos: the suits, or with --wedding / --mother / --ball / --kids / --evening / --long / --luxury /
--guest / --filipiniana / --barong / --dresses / --bridesmaid the wedding, mother, ball, kids, evening, long, luxury or guest gowns, the
filipinianas, the barongs, the dresses or the bridesmaid dresses. For each design it takes the two pictures from that set's folder, matches them
to the design's front photo (the same height on a white picture of the same size, gowns/view_fit.py), uploads them and sets them on every size of
the design. The front photo is never changed. A design that already has a view keeps it (--replace uploads it again).

    --wedding         the wedding gowns instead of the suits
    --mother          the mother gowns instead of the suits
    --ball            the ball gowns (Ball Gown Tulle) instead of the suits
    --kids            the kids gowns instead of the suits
    --filipiniana     the filipinianas instead of the suits
    --evening         the evening gowns instead of the suits
    --long            the long gowns instead of the suits
    --luxury          the luxury gowns instead of the suits
    --barong          the barongs instead of the suits
    --dresses         the dresses instead of the suits
    --guest           the guest gowns instead of the suits
    --bridesmaid      the bridesmaid dresses instead of the suits
    --design NAME     only this design (can be repeated); without it, the whole set
    --dry-run         report what would happen: nothing is uploaded or saved
    --preview FOLDER  also write the matched pictures there, to look at them
    --folder FOLDER   where the pictures are. Suits: Downloads\\Arabela Suits\\views, one Suit_NN folder per suit.
                      Wedding gowns: Downloads\\Arabela Wedding Gowns\\views, one Gown_NN folder per gown (Gown_07 is Wedding Gown 7).
                      Mother gowns: Downloads\\Arabela Mother Gowns\\views, one Mother_Gown_NN folder per gown, numbered in the order of
                      the names (01 is Beige Mother Gown 1, 30 is Silver Mother Gown 4).
                      Ball gowns: Downloads\\Arabela Ball Gowns\\views, one Ball_Gown_NN folder per gown, numbered in the order of the
                      names (01 is Beige Ball Gown Tulle 1, 50 is Yellow and Black Ball Gown Tulle 1); each folder has a name.txt.
                      Kids gowns: Downloads\\Arabela Kids Gowns\\views, one Kids_Gown_NN folder per gown, numbered like the pictures
                      received (colour by colour, "Pink and ..." before the plain pinks: 01 is Blue Kids Gown 1, 12 is Pink Kids
                      Gown 1, 33 is Yellow Kids Gown 2).
                      Filipinianas: Downloads\\Arabela Filipiniana\\views, one Filipiniana_NN folder per design, numbered the same way
                      (01 is Beige Filipiniana 1, 13 is Black Filipiniana 1, 30 is Silver Filipiniana 2).
                      Evening gowns: Downloads\\Arabela Evening Gowns\\views, one Evening_Gown_NN folder per gown, numbered in the order
                      of the names (01 is Black Evening Gown 1, 15 is Emerald Green Evening Gown 1, 25 is White Evening Gown 4).
                      Long gowns: Downloads\\Arabela Long Gowns\\views, one Long_Gown_NN folder per gown, numbered like the pictures
                      received ("Black and White" before the plain blacks: 01 is Black and White Long Gown 1, 02 is Black Long Gown 1,
                      22 is Silver Long Gown 4, 25 is White Long Gown 3).
                      Luxury gowns: Downloads\\Arabela Luxury Gowns\\views, one Luxury_Gown_NN folder per gown, numbered the same way
                      (01 is Black and Red Luxury Gown 1, 16 is Red and Gold Luxury Gown 1, 17 is Red Luxury Gown 1, 21 is Silver
                      Luxury Gown 2).
                      Barongs: Downloads\\Arabela Barong Gowns\\views, one Barong_NN folder per design, numbered like the pictures
                      received (01 is Beige Barong 2, 02 to 04 are White Barong 1 to 3, 05 is White & Light Blue Barong 1, then
                      06 is Beige Barong 1 and 07 is Beige Barong 3).
                      Dresses: Downloads\\Arabela Dress Gowns\\views, one Dress_NN folder per dress, numbered in the order of the names
                      (01 is Beige Dress 1, 09 is Yellow Dress 1).
                      Guest gowns: Downloads\\Arabela Guest Gowns\\views, one Guest_Gown_NN folder per gown, numbered in the order of
                      the names (01 is Blue Guest Gown 1, 11 is Rose Gold Guest Gown 1, 17 is Slate Blue Guest Gown 2).
                      Bridesmaid dresses: Downloads\\Arabela Bridesmaid Gowns\\views, one Bridesmaid_Gown_NN folder per dress,
                      numbered like the pictures received (01 is Black Bridesmaid Dress 1, 02 is Navy Blue Bridesmaid Dress 1,
                      13 is White Bridesmaid Dress 2, then 14 is Black Bridesmaid Dress 4 and 15 is Dusty Blue Bridesmaid Dress 2)."""
from pathlib import Path
from typing import NamedTuple

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.management.base import BaseCommand, CommandError

from arabela_admin.views import _save_gown_photo
from gowns import design_details, photos, view_fit
from gowns.models import Gown

# The picture folders are numbered in the order of the names: Suit_01 is the first, Suit_23 the last.
SUITS = (
    "Chinese Collar Gray 1", "Chinese Collar Khaki 1", "Chinese Collar Light Blue 1", "Chinese Collar Light Gray 1", "Chinese Collar Light Gray 2",
    "Chinese Collar Navy Blue 1", "Chinese Collar Old Rose 1", "Chinese Collar Red 1", "Chinese Collar Red 2", "Chinese Collar Royal Blue 1",
    "Chinese Collar White 1", "Coat Sequence Black & Gold 1", "Coat Sequence Black 1", "Coat Sequence Black, Green & Gray 1",
    "Regular Collar Black 1", "Regular Collar Dusty Blue 1", "Regular Collar Gray 1", "Regular Collar Light Blue 1", "Regular Collar Light Gray 1",
    "Regular Collar Mint Green 1", "Regular Collar Purple 1", "Regular Collar Royal Blue 1", "Regular Collar White 1",
)
WEDDING_GOWNS = tuple(f"Wedding Gown {number}" for number in range(1, 29))
MOTHER_GOWNS = tuple(f"{colour} Mother Gown {number}" for colour, count in (
    ("Beige", 3), ("Blue", 3), ("Champagne", 3), ("Emerald Green", 3), ("Gold", 6), ("Navy Blue", 1), ("Pink", 4), ("Purple", 1),
    ("Rose Gold", 2), ("Silver", 4)) for number in range(1, count + 1))
BALL_GOWNS = tuple(f"{colour} Ball Gown Tulle {number}" for colour, count in (
    ("Beige", 1), ("Black", 1), ("Black and Beige", 1), ("Dusty Blue", 1), ("Emerald Green", 2), ("Green", 2), ("Light Blue", 3),
    ("Light Green", 2), ("Light Pink", 1), ("Light Purple", 1), ("Light Yellow", 1), ("Navy Blue", 1), ("Old Rose", 3), ("Peach", 1),
    ("Pink", 5), ("Pink and Beige", 1), ("Pink and Gray", 2), ("Pink and Light Blue", 3), ("Purple", 2), ("Red", 7), ("Red and Black", 1),
    ("White", 3), ("Yellow", 4), ("Yellow and Black", 1)) for number in range(1, count + 1))
KIDS_GOWNS = tuple(f"{colour} Kids Gown {number}" for colour, count in (
    ("Blue", 3), ("Lavender", 3), ("Maroon", 1), ("Mint Green", 1), ("Peach", 1), ("Pink and Blue", 1), ("Pink and Violet", 1), ("Pink", 10),
    ("Purple", 3), ("Red", 3), ("Rose Gold", 1), ("Rose", 1), ("Violet", 1), ("White", 1), ("Yellow", 2)) for number in range(1, count + 1))
FILIPINIANAS = tuple(f"{colour} Filipiniana {number}" for colour, count in (
    ("Beige", 9), ("Black and Beige", 1), ("Black and Purple", 1), ("Black and White", 1), ("Black", 3), ("Blue", 1), ("Cream", 2), ("Gold", 1),
    ("Gray", 1), ("Multicolored", 1), ("Navy Blue", 1), ("Peach", 1), ("Pink", 4), ("Red", 1), ("Silver", 2)) for number in range(1, count + 1))
EVENING_GOWNS = tuple(f"{colour} Evening Gown {number}" for colour, count in (
    ("Black", 4), ("Blush Pink", 1), ("Burgundy", 4), ("Champagne", 2), ("Cream", 1), ("Dusty Rose", 2), ("Emerald Green", 1), ("Gold", 1),
    ("Maroon", 1), ("Navy Blue", 1), ("Rose Gold", 1), ("Rust Brown", 1), ("Silver", 1), ("White", 4)) for number in range(1, count + 1))
LONG_GOWNS = tuple(f"{colour} Long Gown {number}" for colour, count in (
    ("Black and White", 1), ("Black", 5), ("Blue", 1), ("Burgundy", 2), ("Champagne", 2), ("Dusty Pink", 1), ("Navy Blue", 1), ("Rose Gold", 5),
    ("Silver", 4), ("White", 3)) for number in range(1, count + 1))
LUXURY_GOWNS = tuple(f"{colour} Luxury Gown {number}" for colour, count in (
    ("Black and Red", 1), ("Black", 1), ("Burgundy", 3), ("Charcoal", 1), ("Emerald Green", 2), ("Lavender", 1), ("Light Pink", 1),
    ("Maroon", 1), ("Navy Blue", 2), ("Peach", 1), ("Purple", 1), ("Red and Gold", 1), ("Red", 1), ("Rose Gold", 1), ("Royal Blue", 1),
    ("Silver", 2)) for number in range(1, count + 1))
BARONGS = ("Beige Barong 2", "White Barong 1", "White Barong 2", "White Barong 3", "White & Light Blue Barong 1", "Beige Barong 1",
           "Beige Barong 3")        # the order the pictures were numbered in; the last two came later
DRESSES = tuple(f"{colour} Dress {number}" for colour, count in (
    ("Beige", 1), ("Light Pink", 3), ("Navy Blue", 1), ("Old Rose", 1), ("Pink", 1), ("White", 1), ("Yellow", 1)) for number in range(1, count + 1))
GUEST_GOWNS = tuple(f"{colour} Guest Gown {number}" for colour, count in (
    ("Blue", 1), ("Blush Pink", 2), ("Brown", 1), ("Champagne", 2), ("Navy Blue", 1), ("Pink", 1), ("Purple", 1), ("Red", 1), ("Rose Gold", 1),
    ("Sage Green", 3), ("Silver", 1), ("Slate Blue", 2)) for number in range(1, count + 1))
BRIDESMAIDS = tuple(f"{colour} Bridesmaid Dress {number}" for colour, number in (        # the order the pictures were numbered in
    ("Black", 1), ("Navy Blue", 1), ("Navy Blue", 2), ("Black", 2), ("Black", 3), ("Old Rose", 1), ("White", 3), ("Beige", 1),
    ("Dusty Blue", 1), ("Emerald Green", 1), ("Sage Green", 1), ("White", 1), ("White", 2), ("Black", 4), ("Dusty Blue", 2)))
# These pictures show a mannequin head or a stand in one view and not in the front, so matching the whole figure would shrink the dress. They are
# matched by where the dress starts and ends instead (view_fit.fit_to_front, spans): ((front top, bottom), (view top, bottom)), as shares of
# each picture's height, read off these designs' present photos.
BY_THE_DRESS = {
    "Champagne Mother Gown 1": {"side": ((0.277, 0.877), (0.299, 0.872)), "back": ((0.277, 0.877), (0.264, 0.855))},
    "Champagne Mother Gown 3": {"side": ((0.195, 0.878), (0.108, 0.825)), "back": ((0.195, 0.878), (0.097, 0.856))},
    "Rose Gold Mother Gown 2": {"side": ((0.21, 0.985), (0.21, 0.985)), "back": ((0.21, 0.985), (0.21, 0.985))},
    # Filipinianas: 3's front hangs on a short bare torso that its views don't copy exactly; 7 and 15 show a stand below the dress on the front.
    "Beige Filipiniana 3": {"side": ((0.198, 0.83), (0.232, 0.695)), "back": ((0.198, 0.83), (0.238, 0.695))},
    "Beige Filipiniana 7": {"side": ((0.131, 0.83), (0.117, 0.881)), "back": ((0.131, 0.83), (0.118, 0.885))},
    "Black Filipiniana 3": {"side": ((0.129, 0.853), (0.124, 0.867)), "back": ((0.129, 0.853), (0.123, 0.869))},
}
EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")


class PictureSet(NamedTuple):
    category: str
    names: tuple            # the first name's pictures are number 01, the next 02, and so on
    prefix: str             # folder and file names: Suit_01\Suit_01_Side.png
    folder: Path            # where the pictures are, unless --folder says otherwise
    kind: str               # what one is called in messages
    tells_swapped: bool     # a suit's side is always narrower than its back, so swapped files show; a wedding gown's train can make its side wider


SUIT_SET = PictureSet(Gown.Category.SUIT, SUITS, "Suit", Path.home() / "Downloads" / "Arabela Suits" / "views", "suit", True)
WEDDING_SET = PictureSet(Gown.Category.WEDDING_GOWN, WEDDING_GOWNS, "Gown", Path.home() / "Downloads" / "Arabela Wedding Gowns" / "views",
                         "wedding gown", False)
MOTHER_SET = PictureSet(Gown.Category.MOTHER_GOWN, MOTHER_GOWNS, "Mother_Gown", Path.home() / "Downloads" / "Arabela Mother Gowns" / "views",
                        "mother gown", False)
BALL_SET = PictureSet(Gown.Category.BALL_GOWN_TULLE, BALL_GOWNS, "Ball_Gown", Path.home() / "Downloads" / "Arabela Ball Gowns" / "views",
                      "ball gown", False)
KIDS_SET = PictureSet(Gown.Category.KIDS_GOWN, KIDS_GOWNS, "Kids_Gown", Path.home() / "Downloads" / "Arabela Kids Gowns" / "views",
                      "kids gown", False)
FILIPINIANA_SET = PictureSet(Gown.Category.FILIPINIANA, FILIPINIANAS, "Filipiniana",
                             Path.home() / "Downloads" / "Arabela Filipiniana" / "views", "filipiniana", False)
EVENING_SET = PictureSet(Gown.Category.EVENING_GOWN, EVENING_GOWNS, "Evening_Gown", Path.home() / "Downloads" / "Arabela Evening Gowns" / "views",
                         "evening gown", False)
LONG_SET = PictureSet(Gown.Category.LONG_GOWN, LONG_GOWNS, "Long_Gown", Path.home() / "Downloads" / "Arabela Long Gowns" / "views",
                      "long gown", False)
LUXURY_SET = PictureSet(Gown.Category.LUXURY_GOWN, LUXURY_GOWNS, "Luxury_Gown", Path.home() / "Downloads" / "Arabela Luxury Gowns" / "views",
                        "luxury gown", False)
BARONG_SET = PictureSet(Gown.Category.BARONG, BARONGS, "Barong", Path.home() / "Downloads" / "Arabela Barong Gowns" / "views", "barong", True)
DRESS_SET = PictureSet(Gown.Category.DRESSES, DRESSES, "Dress", Path.home() / "Downloads" / "Arabela Dress Gowns" / "views", "dress", False)
GUEST_SET = PictureSet(Gown.Category.GUEST_GOWN, GUEST_GOWNS, "Guest_Gown", Path.home() / "Downloads" / "Arabela Guest Gowns" / "views",
                       "guest gown", False)
BRIDESMAID_SET = PictureSet(Gown.Category.BRIDESMAID_DRESSES, BRIDESMAIDS, "Bridesmaid_Gown",
                            Path.home() / "Downloads" / "Arabela Bridesmaid Gowns" / "views", "bridesmaid dress", False)


def _shape(data):
    """How wide the garment is for its height (a side view is much narrower than a back view)."""
    left, top, right, bottom = view_fit.garment(view_fit.open_photo(data))[1]
    return (right - left) / (bottom - top)


class Command(BaseCommand):
    help = "Uploads the side and back photos of the suits (or another category), matched to each front photo."

    def add_arguments(self, parser):
        which = parser.add_mutually_exclusive_group()
        which.add_argument("--wedding", action="store_true")
        which.add_argument("--mother", action="store_true")
        which.add_argument("--ball", action="store_true")
        which.add_argument("--kids", action="store_true")
        which.add_argument("--filipiniana", action="store_true")
        which.add_argument("--evening", action="store_true")
        which.add_argument("--long", action="store_true")
        which.add_argument("--luxury", action="store_true")
        which.add_argument("--barong", action="store_true")
        which.add_argument("--dresses", action="store_true")
        which.add_argument("--guest", action="store_true")
        which.add_argument("--bridesmaid", action="store_true")
        parser.add_argument("--folder")
        parser.add_argument("--design", action="append", default=[])
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--replace", action="store_true")
        parser.add_argument("--preview")

    def handle(self, *args, **options):
        sets = (("wedding", WEDDING_SET), ("mother", MOTHER_SET), ("ball", BALL_SET), ("kids", KIDS_SET), ("filipiniana", FILIPINIANA_SET),
                ("evening", EVENING_SET), ("long", LONG_SET), ("luxury", LUXURY_SET), ("barong", BARONG_SET), ("dresses", DRESS_SET),
                ("guest", GUEST_SET), ("bridesmaid", BRIDESMAID_SET))
        pictures = next((chosen for flag, chosen in sets if options[flag]), SUIT_SET)
        folder = Path(options["folder"] or pictures.folder)
        if not folder.is_dir():
            raise CommandError(f"There is no folder {folder}. Point --folder at the folder holding {pictures.prefix}_01 ... "
                               f"{pictures.prefix}_{len(pictures.names):02d}.")
        known = {name.casefold(): name for name in pictures.names}
        unknown = [name for name in options["design"] if name.strip().casefold() not in known]
        if unknown:
            raise CommandError(f"Not one of the {len(pictures.names)} {pictures.kind}s: {', '.join(unknown)}. The names are:\n  "
                               + "\n  ".join(pictures.names))
        names = [known[name.strip().casefold()] for name in options["design"]] or list(pictures.names)
        preview = Path(options["preview"]) if options["preview"] else None
        if preview:
            preview.mkdir(parents=True, exist_ok=True)
        dry = options["dry_run"]
        if not dry and "postgresql" in settings.DATABASES["default"]["ENGINE"] and isinstance(default_storage, FileSystemStorage):
            raise CommandError("This computer would save the pictures on its own disk (no CLOUDINARY_ settings in .env), so the shop's website "
                               "couldn't show them. Add the Cloudinary settings, then run it again.")
        done = skipped = 0
        for name in names:
            if self.one(pictures, name, folder, preview, dry, options["replace"]):
                done += 1
            else:
                skipped += 1
        verb = "would get" if dry else "got"
        self.stdout.write(f"\n{done} {pictures.kind} design(s) {verb} side/back photos; {skipped} left as they were."
                          + (" Nothing was saved (dry run)." if dry else ""))

    def one(self, pictures, name, folder, preview, dry, replace):
        stem = f"{pictures.prefix}_{pictures.names.index(name) + 1:02d}"
        units = list(Gown.objects.filter(category=pictures.category, name__iexact=name))
        if not units:
            self.stdout.write(f"{name}: no gown with this name in the {pictures.category.label} category, skipped")
            return False
        current = design_details.photos_of(units)
        wanted = [view for view in ("side", "back") if replace or not current[f"{view}_photo_url"]]
        if not wanted:
            self.stdout.write(f"{name}: already has its side and back, skipped")
            return False
        files = {}
        for view in ("side", "back"):
            candidates = sorted(p for p in (folder / stem).glob(f"{stem}_{view.title()}.*") if p.suffix.lower() in EXTENSIONS)
            if candidates:
                files[view] = candidates[0].read_bytes()
        try:
            if pictures.tells_swapped and len(files) == 2 and _shape(files["side"]) > _shape(files["back"]):
                files = {"side": files["back"], "back": files["side"]}
                self.stdout.write(f"{name}: the Side and Back files are the wrong way round, so they are used swapped")
        except view_fit.CannotFit:
            pass        # reported below, for the picture that can't be used
        front = photos.read(current["photo_url"])
        if front is None:
            self.stdout.write(f"{name}: its front photo couldn't be read just now, skipped")
            return False
        fitted = {}
        for view in wanted:
            if view not in files:
                self.stdout.write(f"{name}: no {view.title()} picture in {stem}")
                continue
            try:
                fitted[view] = view_fit.fit_to_front(files[view], front, BY_THE_DRESS.get(name, {}).get(view))
            except view_fit.CannotFit as reason:
                self.stdout.write(f"{name}: the {view} picture isn't used: {reason}")
        if not fitted:
            return False
        if preview:
            for view, data in fitted.items():
                (preview / f"{stem}_{view.title()}.jpg").write_bytes(data)
        views = " and ".join(fitted)
        if dry:
            self.stdout.write(f"{name}: would upload the {views} to {len(units)} gown(s)")
            return True
        for view, data in fitted.items():
            url = _save_gown_photo(ContentFile(data, name=f"{stem}_{view.title()}.jpg"))
            design_details.share_photos(pictures.category, name, {f"{view}_photo_url": url})
        self.stdout.write(f"{name}: {views} uploaded to {len(units)} gown(s)")
        return True
