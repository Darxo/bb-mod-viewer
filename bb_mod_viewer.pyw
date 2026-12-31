# BB Mod Viewer for Battle Brothers
#
# Shows which mods are in the data folder of the game, what they require and which of them nobody needs.
#
# What this script does NOT do:
#	- It never writes, moves or deletes any file
#	- It never connects to the internet
#	- It never runs code from a mod. Mods are only read as text
#
# It needs Python 3.10 or newer and nothing else

import re
from pathlib import Path
from tkinter import Text, Tk, ttk
from tkinter.filedialog import askdirectory
from tkinter.font import nametofont
from zipfile import BadZipFile, ZipFile

VERSION = "1.0.0"	# Shown in the window title, so that we can recognize outdated versions on screenshots

MODERN = "Modern Hooks"
LEGACY = "Old mod_hooks"
OTHER = "Other"
FRAMEWORK_IDS = {MODERN: "mod_modern_hooks", LEGACY: "mod_hooks"}	# Every mod needs the framework it registers with, but no mod declares that
ENGINE_ID = "mod_modern_engine"	# Registered by a different game engine and not by a zip, so we can't check it
LAUNCHER_ID = "mod_msu_launcher"


# ---------- Reading Squirrel code as text ----------

STRING = r'"(?:\\.|[^"\\\n])*"'
QUOTED = r'@"(?:[^"]|"")*"|' + STRING + r"|'(?:\\.|[^'\\\n])*'"
COMMENT_REGEX = re.compile(QUOTED + r"|//[^\n]*|#[^\n]*|/\*.*?\*/", re.DOTALL)
SYNTAX_REGEX = re.compile(QUOTED + r"|[()\[\]{},]")
ITEM_REGEX = re.compile(r"\s*(?:(?P<string>" + STRING + r")|(?P<number>\d+(?:\.\d+)*)|(?P<path>(?:::)?[A-Za-z_]\w*(?:\.\w+)*))")
VALUE = r'"?\s*(?:<-|=(?!=)|:(?!:))\s*((?:' + STRING + r'|[^\n,;}"])+)'	# What follows the name of a variable or table field
CALL_REGEX = re.compile(r"(?<![\w.])(?:::|this\.)?(mods_registerMod|mods_queue|Hooks\.register|Hooks\.__unverifiedRegister)\s*\(|\.(require)\s*\(")

# Matches "mod_msu", "mod_msu >= 1.2.0 (Name) [Details]" and the older "mod_msu(>=1.2.0)"
REQUIREMENT_REGEX = re.compile(r"(\w+)\s*(?:\(?\s*([<>=!]=?)\s*([\w.+-]+)|\((\d[\w.+-]*)\))?")


def remove_comments(text):
	return COMMENT_REGEX.sub(lambda match: match.group() if match.group()[0] in "\"'@" else " ", text)


def read_block(text, start):
	"""Return the comma separated parts from start up to the closing bracket"""
	parts, depth = [], 0
	for match in SYNTAX_REGEX.finditer(text, start):
		token = match.group()
		if token in ("(", "[", "{"):
			depth += 1
		elif token in (")", "]", "}"):
			if depth == 0:
				return parts + [text[start:match.start()]]
			depth -= 1
		elif token == "," and depth == 0:
			parts.append(text[start:match.start()])
			start = match.end()
	return parts + [text[start:]]


class CodeReader:
	"""Finds the values of variables in the .nut files of one zip, e.g. what ::Reforged.Version stands for"""

	def __init__(self, archive):
		self.archive = archive
		self.names = [name for name in archive.namelist() if name.lower().endswith(".nut")]
		self.texts = {}

	def get_text(self, name):
		if name not in self.texts:
			data = self.archive.read(name)
			try:
				text = data.decode("utf-8-sig")
			except UnicodeDecodeError:
				text = data.decode("cp1252", "replace")
			self.texts[name] = remove_comments(text)
		return self.texts[name]

	def find_field(self, table, field, text):
		"""Look for table.field in one file. Return the code of its value or None"""
		match = re.search(rf"\b{table}\.{field}{VALUE}", text)	# ::Table.Field <- value
		if match:
			return match.group(1)

		for match in re.finditer(rf"\b{table}\s*(?:<-|=)\s*(?:[\w:.]+\s*(?:<-|=)\s*)?\{{", text):	# ::Table <- { Field = value }
			block = ",".join(read_block(text, match.end()))
			while re.search(r"\{[^{}]*\}", block):	# Fields of nested tables could have the same name
				block = re.sub(r"\{[^{}]*\}", "0", block)
			match = re.search(rf"\b{field}{VALUE}", block)
			if match:
				return match.group(1)
		return None

	def find_value(self, path, text):
		"""Return the code of the value that path stands for, and the file content it was found in"""
		*tables, field = path.lstrip(":").split(".")
		if not tables or tables == ["this"]:
			match = re.search(rf"\blocal\s+{field}{VALUE}", text) or re.search(rf"(?<![\w.]){field}{VALUE}", text)
			return (match.group(1), text) if match else (None, text)

		table = tables[-1]
		value = self.find_field(table, field, text)
		if value is not None:
			return value, text

		match = re.search(rf"\blocal\s+{table}\s*=\s*((?:::)?[A-Za-z_][\w.]*)\s*[;\n]", text)	# local table = ::SomethingElse;
		if match and match.group(1).split(".")[-1] != table:
			return self.find_value(f"{match.group(1)}.{field}", text)

		for name in self.names:
			other_text = self.get_text(name)
			value = self.find_field(table, field, other_text) if table in other_text else None
			if value is not None:
				return value, other_text
		return None, text

	def resolve(self, code, text, position=0, depth=0):
		"""Turn code like "a" + ::B.C into its text. Return None as text if that is not possible, and the end position"""
		result = ""
		while True:
			match = ITEM_REGEX.match(code, position)
			if match is None or depth > 8:	# The limit protects us from variables that refer to each other
				return None, position + 1
			position = match.end()
			if match["string"]:
				value = match["string"][1:-1].replace('\\"', '"')
			elif match["number"]:
				value = match["number"]
			else:
				value, value_text = self.find_value(match["path"], text)
				if value is not None:
					value = self.resolve(value, value_text, 0, depth + 1)[0]
			if code[position:position + 1] in ("(", "["):	# The result of a function is unknown to us
				value = None
			result = None if value is None or result is None else result + value

			plus = re.compile(r"\s*\+").match(code, position)
			if plus is None:
				return result, position
			position = plus.end()

	def resolve_list(self, code, text, depth=0):
		"""Return all strings in code. Each entry can be a string, an array or a variable that contains one of them"""
		ret, position = [], 0
		while position < len(code):
			match = ITEM_REGEX.match(code, position)
			if match is None:
				position += 1	# Brackets, commas and whitespace. Commas are optional in Squirrel, so we don't rely on them
				continue

			array = match["path"] and re.search(rf"\b{re.escape(match['path'].split('.')[-1])}\s*(?:<-|=)\s*\[", text)
			if array and depth < 3:
				ret += self.resolve_list(",".join(read_block(text, array.end())), text, depth + 1)
				position = match.end()
				continue

			value, position = self.resolve(code, text, position)
			if value is not None:
				ret.append(value)
		return ret


# ---------- Versions and requirements ----------

SEMVER_REGEX = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?")


def parse_version(version):
	"""Return a sortable value. Like in Modern Hooks, a plain number like 1.04 counts as newer than any 1.2.3 version"""
	match = SEMVER_REGEX.fullmatch(version)
	if match:
		numbers = tuple(int(number) for number in match.group(1, 2, 3))
		if match.group(4) is None:
			return (0, numbers, 1)
		return (0, numbers, 0, [(0, int(part), "") if part.isdigit() else (1, 0, part) for part in match.group(4).split(".")])
	match = re.match(r"\d+(?:\.\d+)?", version)
	return (1, float(match.group())) if match else None


class Requirement:
	def __init__(self, mod_id, operator=None, version=None):
		self.mod_id = mod_id
		self.operator = operator
		self.version = version

	def __str__(self):
		return f"{self.mod_id} {self.operator} {self.version}" if self.version else self.mod_id

	def is_met_by(self, version):
		wanted, actual = parse_version(self.version or ""), parse_version(version or "")
		if wanted is None or actual is None:	# We only complain if we are sure
			return True
		return {
			"<": actual < wanted, "<=": actual <= wanted, ">": actual > wanted, ">=": actual >= wanted,
			"!": actual != wanted, "!=": actual != wanted,
		}.get(self.operator, actual == wanted)


def parse_requirement(text):
	match = REQUIREMENT_REGEX.match(text.strip())
	if match is None:
		return None
	mod_id, operator, version, plain_version = match.groups()
	return Requirement(mod_id, operator or ("=" if plain_version else None), version or plain_version)


# ---------- Mods ----------

class Mod:
	def __init__(self, mod_id, version, name, depth):
		self.id = mod_id
		self.version = version
		self.name = name or mod_id
		self.depth = depth	# How many folders deep its registration is
		self.kinds = set()
		self.requirements = []


class ModZip:
	"""One zip in the data folder. It can contain several mods, or none that we can recognize"""

	def __init__(self, path, vanilla_files):
		self.path = path
		self.mods = []
		self.files = {}	# File key -> file name. Only files that could collide with those of another mod
		self.overwritten = []	# Files of the game that this zip replaces
		self.problems = []
		self.used_frameworks = set()
		self.is_compiled = False
		self.is_damaged = False
		# These are filled by Library, because they depend on the other zips
		self.all_requirements = set()
		self.required_by = []
		self.only_needed_here = []
		self.file_conflicts = {}	# Other ModZip -> names of the files that both contain. Vanilla files are in self.overwritten

		try:
			with ZipFile(path) as archive:
				files = [name for name in archive.namelist() if not name.endswith("/")]
				self.files = {get_file_key(name): name for name in files if "/" in name and not name.startswith(".")}	# Skips e.g. readme.txt and .git
				self.overwritten = sorted(name for name in files if get_file_key(name) in vanilla_files)
				self.read_mods(archive, files)
		except Exception as error:	# Damaged or encrypted. The other mods should still be shown
			self.problems.append(f"Can not be read: {error}")
			self.is_damaged = True

		# The mod with the most requirements is usually the main one, the others are its parts
		self.mods.sort(key=lambda mod: (-len(mod.requirements), mod.depth))
		kinds = set().union(*(mod.kinds for mod in self.mods))
		self.kind = MODERN if MODERN in kinds else LEGACY if LEGACY in kinds else OTHER
		self.ids = {mod.id for mod in self.mods}
		self.name = self.mods[0].name if self.mods else path.stem
		self.title = self.name + (f" (+{len(self.mods) - 1})" if len(self.mods) > 1 else "")
		self.version = (self.mods[0].version or "?") if self.mods else ""

	def read_mods(self, archive, files):
		preload = [name for name in files if name.lower().startswith("scripts/!mods_preload/")]
		self.is_compiled = any(name.lower().endswith(".cnut") for name in preload)
		reader = CodeReader(archive)
		for name in preload:
			if name.lower().endswith(".nut"):
				self.read_registrations(reader, reader.get_text(name), name.count("/"))

	def read_registrations(self, reader, text, depth):
		current = None	# Requirements belong to the mod that was registered last in the same file
		if re.search(r"\bmods_\w+\s*\(", text):
			self.used_frameworks.add(LEGACY)
		if re.search(r"::Hooks\.", text):
			self.used_frameworks.add(MODERN)

		for match in CALL_REGEX.finditer(text):
			function = match.group(1) or match.group(2)
			arguments = read_block(text, match.end())

			if function == "require":
				if current is not None:
					current.requirements += filter(None, map(parse_requirement, reader.resolve_list(",".join(arguments), text)))
				continue

			mod_id = reader.resolve(arguments[0], text)[0]
			if function == "mods_queue":
				target = next((mod for mod in self.mods if mod.id == mod_id), current)
				expression = reader.resolve(arguments[1], text)[0] if len(arguments) > 1 else None
				if target is None or expression is None:
					continue
				for part in expression.split(","):
					if part.strip() and part.strip()[0] not in "!<>":	# These are conflicts and load order, which we ignore
						target.requirements += filter(None, [parse_requirement(part)])
				continue

			# Modern Hooks and old versions of MSU register the game itself and its DLCs as mods
			if mod_id is None or len(arguments) < 2 or mod_id == "vanilla" or mod_id.startswith("dlc"):
				continue
			current = next((mod for mod in self.mods if mod.id == mod_id), None)
			if current is None:
				version = reader.resolve(arguments[1], text)[0]
				name = reader.resolve(arguments[2], text)[0] if len(arguments) > 2 else None
				current = Mod(mod_id, version, name, depth)
				self.mods.append(current)
			current.kinds.add(LEGACY if function == "mods_registerMod" else MODERN)

	def get_requirements(self):
		"""Return what this zip needs from outside. If a mod is required several times, the entries with a version win"""
		ret = {}
		for mod in self.mods:
			for requirement in mod.requirements:
				ret.setdefault(str(requirement), requirement)
		for mod_id in [requirement.mod_id for requirement in ret.values() if requirement.version]:
			ret.pop(mod_id, None)

		# A mod that supports both frameworks needs neither of them in particular
		for kinds in [mod.kinds for mod in self.mods] or [self.used_frameworks]:
			if len(kinds) == 1:
				framework_id = FRAMEWORK_IDS[next(iter(kinds))]
				if all(requirement.mod_id != framework_id for requirement in ret.values()):
					ret[framework_id] = Requirement(framework_id)
		return [requirement for requirement in ret.values() if requirement.mod_id not in self.ids]


def get_file_key(name):
	"""The game ships compiled .cnut scripts, mods replace them with .nut scripts. Both count as the same file"""
	return name.lower().removesuffix(".cnut").removesuffix(".nut")


def is_game_id(mod_id):
	return mod_id == "vanilla" or mod_id.startswith("dlc_") or mod_id == ENGINE_ID


class Library:
	"""All zips of one data folder and how they depend on each other"""

	def __init__(self, data_folder):
		vanilla_files = set()
		for path in data_folder.glob("data_*.dat"):	# These are normal zip files
			try:
				with ZipFile(path) as archive:
					vanilla_files.update(get_file_key(name) for name in archive.namelist() if not name.endswith("/"))
			except (BadZipFile, OSError):
				pass
		self.vanilla_files = vanilla_files
		self.game_version = read_game_version(data_folder)
		self.zips = [ModZip(path, vanilla_files) for path in sorted(data_folder.iterdir()) if path.suffix.lower() == ".zip" and path.is_file()]

		self.providers = {}	# mod ID -> all zips that contain this mod
		for mod_zip in self.zips:
			for mod_id in mod_zip.ids:
				self.providers.setdefault(mod_id, []).append(mod_zip)

		self.find_file_conflicts()
		needs = {mod_zip: {requirement.mod_id for requirement in mod_zip.get_requirements()} for mod_zip in self.zips}
		for mod_zip in self.zips:
			mod_zip.required_by = [other for other in self.zips if other is not mod_zip and needs[other] & mod_zip.ids]
			mod_zip.all_requirements = self.collect_requirements(mod_zip, needs)
			mod_zip.problems += self.find_problems(mod_zip)
		for mod_zip in self.zips:
			mod_zip.only_needed_here = self.find_only_needed_here(mod_zip)

	def find_file_conflicts(self):
		"""Find files that several zips contain under the same path. The game only uses one of them"""
		owners = {}
		for mod_zip in self.zips:
			for key in mod_zip.files:
				owners.setdefault(key, []).append(mod_zip)
		for key, zips in sorted(owners.items()):
			if key.startswith("preload/") and LAUNCHER_ID in self.providers:	# The MSU Launcher merges these files of all mods
				continue
			for mod_zip in zips:
				for other in zips:
					if other is not mod_zip:
						mod_zip.file_conflicts.setdefault(other, []).append(mod_zip.files[key])

	def collect_requirements(self, mod_zip, needs):
		"""Return the IDs of all direct and indirect requirements, without the game and its DLCs"""
		ret, todo = set(), list(needs[mod_zip])
		while todo:
			mod_id = todo.pop()
			if mod_id in ret or mod_id in mod_zip.ids or is_game_id(mod_id):
				continue
			ret.add(mod_id)
			for provider in self.providers.get(mod_id, []):
				todo += needs[provider]
		return ret

	def find_only_needed_here(self, mod_zip):
		"""Return all requirements of mod_zip that nobody would need anymore without it"""
		ret = {provider for mod_id in mod_zip.all_requirements for provider in self.providers.get(mod_id, [])} - {mod_zip}
		while True:
			still_needed = {other for other in ret if any(user is not mod_zip and user not in ret for user in other.required_by)}
			if not still_needed:
				return sorted(ret, key=lambda other: other.name.lower())
			ret -= still_needed

	def check_requirement(self, requirement):
		"""Return the problem with this requirement or None"""
		mod_id = requirement.mod_id
		if mod_id == ENGINE_ID:
			return None
		if mod_id == "vanilla":
			if requirement.is_met_by(self.game_version):
				return None
			return f"Wrong game version: {self.game_version} (needs {requirement.operator} {requirement.version})"
		if mod_id.startswith("dlc_"):
			is_missing = self.vanilla_files and f"scripts/dlc/{mod_id}" not in self.vanilla_files
			return f"Missing DLC: {mod_id}" if is_missing else None

		versions = [mod.version for provider in self.providers.get(mod_id, []) for mod in provider.mods if mod.id == mod_id]
		if not versions:
			return f"Missing: {requirement}"
		if any(requirement.is_met_by(version) for version in versions):
			return None
		return f"Wrong version: {mod_id} {versions[0]} (needs {requirement.operator} {requirement.version})"

	def find_problems(self, mod_zip):
		ret = [self.check_requirement(requirement) for requirement in mod_zip.get_requirements()]
		for mod_id in sorted(mod_zip.ids):
			for other in self.providers[mod_id]:
				if other is not mod_zip:
					ret.append(f"Duplicate: {mod_id} is also in {other.path.name}")
		for other, names in mod_zip.file_conflicts.items():
			ret.append(f"File conflict: {len(names)} {'file is' if len(names) == 1 else 'files are'} also in {other.path.name}")
		return [problem for problem in ret if problem]


def read_game_version(data_folder):
	"""Read e.g. "1,5,2,3" from the exe and return it like Modern Hooks does: "1.5.2-3". Return None if that is not possible"""
	try:
		data = (data_folder.parent / "win32" / "BattleBrothers.exe").read_bytes()
	except OSError:
		return None
	position = data.find("FileVersion".encode("utf-16-le"))
	match = re.search(r"(\d+)[,.] ?(\d+)[,.] ?(\d+)[,.] ?(\d+)", data[position:position + 80].decode("utf-16-le", "replace")) if position >= 0 else None
	return "{}.{}.{}-{}".format(*match.groups()) if match else None


# ---------- Data folder ----------

def find_data_folder(folder):
	"""Accept the data folder itself or the folder of the game. Return None if it is neither"""
	for candidate in (folder, folder / "data"):
		if (candidate / "data_001.dat").is_file():
			return candidate
	return None


# ---------- Window ----------

BACKGROUND, FIELD, BUTTON, BORDER = "#26221d", "#332e27", "#3f382f", "#4a4238"
TEXT, MUTED, SELECTED = "#e6dcc8", "#a89c88", "#7a4a1e"
PROBLEM, NOT_REQUIRED = "#ff8a70", "#d9b45b"

COLUMNS = {	# Title, sort key (None if sorting makes no sense)
	"#0": ("File", lambda mod_zip: mod_zip.path.name.lower()),
	"name": ("Name", lambda mod_zip: mod_zip.name.lower()),
	"version": ("Version", None),
	"requirements": ("Requires", lambda mod_zip: len(mod_zip.all_requirements)),
	"required_by": ("Required by", lambda mod_zip: len(mod_zip.required_by)),
	"overwrites": ("Overwrites", lambda mod_zip: len(mod_zip.overwritten)),
}


class Window(Tk):
	def __init__(self):
		super().__init__()
		self.library = None
		self.rows = {}	# Row in the list -> ModZip
		self.sort_column = "#0"
		self.is_reversed = False
		self.scale = self.winfo_fpixels("1i") / 96	# Always 1.0 on Windows, which enlarges the finished window by itself

		self.title(f"BB Mod Viewer {VERSION}")
		self.geometry(f"{self.scaled(1240)}x{self.scaled(760)}")
		self.apply_colors()
		self.create_widgets()
		self.bind("<F5>", lambda event: self.refresh())
		self.data_folder = find_data_folder(Path(__file__).resolve().parent)	# Works if this script is in the data folder or the game folder
		self.refresh()

	def scaled(self, pixels):
		return round(pixels * self.scale)

	def apply_colors(self):
		self.configure(background=BACKGROUND)
		style = ttk.Style(self)
		style.theme_use("clam")	# The native theme of Windows ignores most colors
		style.configure(".", background=BACKGROUND, foreground=TEXT, fieldbackground=FIELD, bordercolor=BORDER, lightcolor=BACKGROUND, darkcolor=BACKGROUND)
		style.configure("Treeview", background=FIELD, rowheight=nametofont("TkDefaultFont").metrics("linespace") + self.scaled(8))
		style.map("Treeview", background=[("selected", SELECTED)], foreground=[("selected", "#ffffff")])
		for name in ("Treeview.Heading", "TButton"):
			style.configure(name, background=BUTTON)
			style.map(name, background=[("active", SELECTED)])
		style.configure("Vertical.TScrollbar", background=BUTTON, troughcolor=BACKGROUND, arrowcolor=TEXT)
		style.map("Vertical.TScrollbar", background=[("disabled", BACKGROUND), ("active", SELECTED)])

	def create_widgets(self):
		top = ttk.Frame(self, padding=8)
		top.pack(fill="x")
		ttk.Button(top, text="Refresh (F5)", command=self.refresh).pack(side="left")
		ttk.Button(top, text="Choose data folder...", command=self.choose_folder).pack(side="left", padx=6)
		self.folder_label = ttk.Label(top, foreground=MUTED)
		self.folder_label.pack(side="left", padx=6)

		self.summary_label = ttk.Label(self, padding=8)
		self.summary_label.pack(side="bottom", fill="x")

		panes = ttk.Panedwindow(self, orient="vertical")
		panes.pack(fill="both", expand=True, padx=8)

		list_frame = ttk.Frame(panes)
		panes.add(list_frame, weight=3)
		self.tree = ttk.Treeview(list_frame, columns=[column for column in COLUMNS if column != "#0"], selectmode="browse")
		for column, (_, sort_key) in COLUMNS.items():
			self.tree.column(column, anchor="w", stretch=False)
			self.tree.heading(column, anchor="w", command=(lambda column=column: self.sort_by(column)) if sort_key else "")
		self.tree.tag_configure("category", foreground=MUTED)
		self.tree.tag_configure("problem", foreground=PROBLEM)
		self.tree.tag_configure("not_required", foreground=NOT_REQUIRED)
		self.tree.bind("<<TreeviewSelect>>", lambda event: self.show_details())
		self.tree.bind("<Double-1>", self.on_double_click)
		self.add_scrollbar(list_frame, self.tree)

		bottom = ttk.Panedwindow(panes, orient="horizontal")
		panes.add(bottom, weight=2)
		self.details = []	# Left and right panel
		for _ in range(2):
			details_frame = ttk.Frame(bottom)
			bottom.add(details_frame, weight=1)
			details = Text(details_frame, height=14, wrap="word", state="disabled", font="TkDefaultFont", relief="flat", padx=10, pady=8,
				background=FIELD, foreground=TEXT, selectbackground=SELECTED, highlightthickness=0)
			details.tag_configure("title", font=(nametofont("TkDefaultFont").actual("family"), 13, "bold"))
			details.tag_configure("heading", foreground=NOT_REQUIRED, spacing1=8)
			details.tag_configure("problem", foreground=PROBLEM)
			self.add_scrollbar(details_frame, details)
			self.details.append(details)

	def add_scrollbar(self, frame, widget):
		scrollbar = ttk.Scrollbar(frame, command=widget.yview)
		widget.configure(yscrollcommand=scrollbar.set)
		scrollbar.pack(side="right", fill="y")
		widget.pack(side="left", fill="both", expand=True)

	def on_double_click(self, event):
		if self.tree.identify_region(event.x, event.y) == "separator":
			self.fit_column(self.tree.identify_column(event.x))
			return "break"	# Otherwise this would also count as a click on the title and sort the list

	def fit_column(self, column):
		"""Make the column as wide as its longest text"""
		column = self.tree.column(column, "id") or "#0"	# Turns e.g. "#1" into "name"
		texts = [COLUMNS[column][0] + " \u25b2"]
		texts += [self.tree.item(row, "text") if column == "#0" else self.tree.set(row, column) for row in self.rows]
		padding = self.scaled(50 if column == "#0" else 12)	# The first column is indented
		self.tree.column(column, width=max(map(nametofont("TkDefaultFont").measure, texts)) + padding)

	def choose_folder(self):
		choice = askdirectory(title="Choose the data folder of Battle Brothers", initialdir=self.data_folder, mustexist=True)
		if choice:
			self.data_folder = find_data_folder(Path(choice))
			self.refresh()

	def refresh(self):
		if self.data_folder is None:
			self.folder_label.configure(text="Please choose the data folder of Battle Brothers. It contains the file data_001.dat")
			self.library = None
		else:
			self.folder_label.configure(text=str(self.data_folder))
			self.library = Library(self.data_folder)
		self.show_list()
		for column in COLUMNS:
			self.fit_column(column)

	def sort_by(self, column):
		self.is_reversed = not self.is_reversed if column == self.sort_column else False
		self.sort_column = column
		self.show_list()

	def show_list(self):
		for column, (title, _) in COLUMNS.items():
			arrow = (" \u25bc" if self.is_reversed else " \u25b2") if column == self.sort_column else ""
			self.tree.heading(column, text=title + arrow)

		selected = {self.rows[row].path for row in self.tree.selection() if row in self.rows}
		self.tree.delete(*self.tree.get_children())
		self.rows = {}
		zips = self.library.zips if self.library else []
		sort_key = COLUMNS[self.sort_column][1]
		for kind in (MODERN, LEGACY, OTHER):
			members = sorted((mod_zip for mod_zip in zips if mod_zip.kind == kind), key=lambda mod_zip: mod_zip.path.name.lower())
			members.sort(key=sort_key, reverse=self.is_reversed)
			if not members:
				continue
			category = self.tree.insert("", "end", text=f"{kind} ({len(members)})", open=True, tags="category")
			for mod_zip in members:
				is_other = mod_zip.kind == OTHER
				tag = "problem" if mod_zip.problems else "" if is_other or mod_zip.required_by else "not_required"
				values = (
					mod_zip.title, mod_zip.version, len(mod_zip.all_requirements), "" if is_other else len(mod_zip.required_by),
					len(mod_zip.overwritten) or "",
				)
				if mod_zip.is_damaged:
					values = (mod_zip.title, "?", "?", "?", len(mod_zip.overwritten) or "?")
				row = self.tree.insert(category, "end", text=mod_zip.path.name, tags=tag, values=values)
				self.rows[row] = mod_zip
				if mod_zip.path in selected:
					self.tree.selection_set(row)

		problems = sum(bool(mod_zip.problems) for mod_zip in zips)
		not_required = sum(mod_zip.kind != OTHER and not mod_zip.required_by for mod_zip in zips)
		self.summary_label.configure(text=f"{len(zips)} zips, {problems} with problems, {not_required} not required by any other mod")
		self.show_details()

	def show_details(self):
		selection = self.tree.selection()
		if selection and selection[0] in self.rows:
			left, right = get_details(self.rows[selection[0]], self.library)
		else:
			left, right = [("Select a mod to see its details", "")], []
		for details, lines in zip(self.details, (left, right)):
			details.configure(state="normal")
			details.delete("1.0", "end")
			for text, tag in lines:
				details.insert("end", text + "\n", tag)
			details.configure(state="disabled")


def get_details(mod_zip, library):
	"""Return the lines of the left and the right details panel, each with the name of its text style"""
	left, right = [(mod_zip.title, "title"), (f"{mod_zip.path.name}, {mod_zip.kind}", "")], []

	def add(heading, lines, style="", panel=left):
		if lines:
			panel.append((heading, "heading"))
			panel.extend((f"    {line}", style) for line in lines)

	def describe(mod_id):
		providers = library.providers.get(mod_id)
		mod = next(mod for mod in providers[0].mods if mod.id == mod_id) if providers else None
		return f"{mod.name} ({mod_id})" if mod and mod.name != mod_id else mod_id

	add("Problems", mod_zip.problems, "problem")
	add("Contains", [f"{mod.name}, ID: {mod.id}, Version: {mod.version or 'unknown'}" for mod in mod_zip.mods])
	if not mod_zip.mods:
		reason = "The zip can't be read" if mod_zip.is_damaged else "Its code is compiled, so we can't read it" if mod_zip.is_compiled else "It does not register as a mod"
		add("Contains", [f"{reason}. Requirements, duplicates and whether other mods need it are therefore unknown"])

	requirements = mod_zip.get_requirements()
	direct_ids = {requirement.mod_id for requirement in requirements}
	add("Requires", [
		describe(requirement.mod_id) + (f" {requirement.operator} {requirement.version}" if requirement.version else "") for requirement in requirements
	])
	add("Requires indirectly", [describe(mod_id) for mod_id in sorted(mod_zip.all_requirements - direct_ids)])
	add("Required by", [other.title for other in mod_zip.required_by])
	add("Only needed by this mod (if you remove it, these are not required anymore either)", [
		f"{other.path.name} ({other.title})" for other in mod_zip.only_needed_here
	])
	for other, names in mod_zip.file_conflicts.items():
		add(f"File conflicts with {other.path.name}", names, panel=right)
	add(f"Overwrites {len(mod_zip.overwritten)} vanilla files", mod_zip.overwritten, panel=right)
	return left, right


if __name__ == "__main__":
	Window().mainloop()
