// Square file-type icons for the browse table Type column.
// Known extensions map to vendored square-o SVGs under
// /assets/icons/file-type-icons/. Extensions without a vendored icon get a
// cached client-generated square SVG badge matching the square-o aesthetic.

export var TYPE_ICON_BASE_URL = '/assets/icons/file-type-icons/';
export var FOLDER_TYPE_ICON = 'folder.svg';
export var EXTENSIONLESS_TYPE_ICON = 'blank.svg';

var STANDALONE_TYPE_ICONS =
  'ac ani apk applescript asp aup aze bak bowerrc bzempty c cal cdda cgi class codekit coffee ' +
  'compile conf cpp cptx crdownload crypt cs css cue cur dart diz dmg download ds_store dsn ' +
  'dtd editorconfig el elf eml fax fla gdp gem gitattributes go gpl gradle h ics idx ifo inc ' +
  'indd info inv j2 jsx kmk kup less lisp lnk lock lua m m4 me mm mng mpd msg msu nes nfo nix ' +
  'ocx odb ods pages pdf phar php pid pl plist pom psd pub pyc reg retry rom rpt rss rst ru ' +
  'sln sol sphinx swd swift swp sys tax tmp tmx torrent tpl ttf twig vb vbs vox wbk wps xcf ' +
  'xfl xml xpi xsd';

var GROUPED_TYPE_ICONS = {
  'accdb': 'accdb mdb',
  'accdt': 'accdt adn',
  'ai': 'ai ait',
  'aspx': 'asax ascx ashx asmx aspx mdf resx',
  'audio': '3ga aa aac aif aifc aiff amr asx au caf dsf flac iff m4a m4b m4r mid midi mod mp2 mp3 mpa mpga oga ogg opus ra wav wma wv',
  'axd': 'axd cd skin',
  'bat': 'bat cmd com',
  'bin': 'bin dat data',
  'browser': 'browser webinfo',
  'cad': 'cad dgn dwg dxf step stl',
  'cert': 'cer crt enc pem rsa',
  'cfg': 'cfg config env inf ini prop properties toml',
  'cfm': 'cfm cfml',
  'chm': 'chm hlp',
  'code-workspace': 'code-workspace vscodeignore',
  'csproj': 'csproj licx vbproj',
  'csv': 'csv tsv',
  'db': 'db dbf pdb sdf sql',
  'dist': 'dist rdl xaml xps xsl',
  'dll': 'dll gadget',
  'docx': 'doc docb docm docx dot dotm dotx',
  'dpj': 'dpj iml war',
  'epub': 'epub fb2 ibooks kf8 lit mobi',
  'exe': 'app exe',
  'flv': 'f4v flv swf',
  'font': 'eot fnt fon otf woff woff2',
  'gitignore': 'coffeelintignore eslintignore gitignore npmignore tfignore',
  'hbs': 'handlebars hbs',
  'hs': 'hs hsl',
  'html': 'htm html',
  'ico': 'icns ico',
  'image': 'arw avif bmp bpg cr2 dng gif heic heif image jfif jpe jpeg jpg jxl nef orf pef png psp raf raw rw2 srw tga tif tiff webp',
  'iso': 'img iso udf vcd',
  'java': 'jar java jsp',
  'js': 'cjs js mjs',
  'json': 'geojson json json5 jsonc jsonl ndjson',
  'key': 'gpg key p12 p7b pfx pgp',
  'kt': 'kt kts',
  'lex': 'lex mo po pot',
  'm3u': 'm3u m3u8 ram xspf',
  'map': 'map sitemap',
  'mc': 'mc mi ph pm',
  'md': 'markdown md mdx mkd',
  'mk': 'mk sed',
  'mov': 'mov qt',
  'mpp': 'mpp mpt',
  'odt': 'odt ott',
  'part': 'part partial',
  'pkg': 'deb msi pkg rpm tar xrb',
  'pptx': 'odp potx pps ppsx ppt pptm pptx',
  'ps1': 'ps1 psd1 psm1',
  'pst': 'ost pst',
  'py': 'ipynb py pyi pyw',
  'rb': 'rb rub',
  'scss': 'sass scss',
  'sh': 'ash bash csh fish ksh sh tcsh wsf zsh',
  'sldm': 'sldm sldx',
  'sqlite': 'db3 sqlite sqlite3',
  'svg': 'eps ps svg wmf',
  'ts': 'cts ts tsx',
  'txt': 'log rdf rtf text txt',
  'vcf': 'vcf vcs',
  'vdi': 'ova ovf vdi vmdk',
  'video': '3g2 3gp asf avi divx m2ts m2v m4v mkv mp4 mpe mpeg mpg mts ogv rm rmvb vob webm wmv',
  'vsd': 'vdx vsd vss vst vsx vtx',
  'xlsx': 'xlm xls xlsm xlsx xlt xltm xltx',
  'yaml': 'asm cson tex yaml yml',
  'zip': '7z ace bz2 cab ear gz lz4 lzma rar sit tbz tbz2 tgz txz xz z zip zst zstd',
};

export var VENDORED_TYPE_ICONS = (function () {
  var map = {};
  STANDALONE_TYPE_ICONS.split(' ').forEach(function (ext) {
    if (ext) map[ext] = ext + '.svg';
  });
  Object.keys(GROUPED_TYPE_ICONS).forEach(function (iconBase) {
    var svg = iconBase + '.svg';
    GROUPED_TYPE_ICONS[iconBase].split(' ').forEach(function (ext) {
      if (ext) map[ext] = svg;
    });
  });
  return map;
}());

export var TYPE_DESCRIPTIONS = {
  '3g2': '3GPP2 Multimedia Video',
  '3ga': '3GPP Audio',
  '3gp': '3GPP Multimedia Video',
  '7z': '7-Zip Archive',
  'aac': 'Advanced Audio Coding',
  'accdb': 'Microsoft Access Database',
  'ace': 'ACE Archive',
  'ai': 'Adobe Illustrator Artwork',
  'aif': 'Audio Interchange File Format',
  'aifc': 'Compressed AIFF Audio',
  'aiff': 'Audio Interchange File Format',
  'alac': 'Apple Lossless Audio',
  'amr': 'Adaptive Multi-Rate Audio',
  'ani': 'Animated Windows Cursor',
  'ape': 'Monkey\'s Audio',
  'apk': 'Android Package',
  'app': 'macOS Application Bundle',
  'applescript': 'AppleScript File',
  'arrow': 'Apache Arrow Data',
  'arw': 'Sony Alpha RAW Image',
  'asc': 'ASCII Armored File',
  'asf': 'Advanced Systems Format Video',
  'asm': 'Assembly Source File',
  'asp': 'Active Server Pages',
  'aspx': 'ASP.NET Web Page',
  'ass': 'Advanced SubStation Alpha Subtitle',
  'astro': 'Astro Component',
  'au': 'Sun Audio File',
  'aup': 'Audacity Project',
  'avi': 'Audio Video Interleave',
  'avif': 'AV1 Image File Format',
  'avro': 'Apache Avro Data',
  'bak': 'Backup File',
  'bash': 'Bash Shell Script',
  'bat': 'Windows Batch Script',
  'bin': 'Binary File',
  'blend': 'Blender 3D Project',
  'bmp': 'Bitmap Image',
  'bpg': 'Better Portable Graphics',
  'bz2': 'Bzip2 Compressed Archive',
  'c': 'C Source File',
  'cab': 'Windows Cabinet Archive',
  'cad': 'CAD Drawing',
  'caf': 'Core Audio Format',
  'cer': 'Security Certificate',
  'cfg': 'Configuration File',
  'cgi': 'Common Gateway Interface Script',
  'chm': 'Compiled HTML Help',
  'cjs': 'CommonJS JavaScript File',
  'class': 'Java Compiled Class',
  'cmd': 'Windows Command Script',
  'coffee': 'CoffeeScript File',
  'com': 'DOS Command Executable',
  'conf': 'Configuration File',
  'config': 'Configuration File',
  'cpp': 'C++ Source File',
  'cr2': 'Canon RAW Image',
  'crdownload': 'Chrome Partial Download',
  'crt': 'Security Certificate',
  'cs': 'C# Source File',
  'csh': 'C Shell Script',
  'cson': 'CoffeeScript Object Notation',
  'csproj': 'C# Project File',
  'css': 'Cascading Style Sheets',
  'csv': 'Comma-Separated Values',
  'cts': 'CommonJS TypeScript File',
  'cue': 'Cue Sheet',
  'cur': 'Windows Cursor',
  'dart': 'Dart Source File',
  'dat': 'Data File',
  'data': 'Data File',
  'db': 'Database File',
  'db3': 'SQLite Database',
  'dbf': 'dBASE Database',
  'deb': 'Debian Software Package',
  'dgn': 'MicroStation CAD Design',
  'divx': 'DivX Video',
  'diz': 'Description in Zip File',
  'dll': 'Dynamic-Link Library',
  'dmg': 'Apple Disk Image',
  'dng': 'Digital Negative RAW Image',
  'doc': 'Microsoft Word Document',
  'docm': 'Microsoft Word Macro Document',
  'docx': 'Microsoft Word Document',
  'dot': 'Microsoft Word Template',
  'dotx': 'Microsoft Word Template',
  'ds_store': 'macOS Directory Metadata',
  'dsf': 'DSD Stream Audio',
  'dtd': 'Document Type Definition',
  'dwg': 'AutoCAD Drawing',
  'dxf': 'Drawing Exchange Format',
  'ear': 'Java Enterprise Archive',
  'editorconfig': 'EditorConfig File',
  'el': 'Emacs Lisp File',
  'elf': 'ELF Executable',
  'eml': 'Email Message',
  'enc': 'Encoded File',
  'env': 'Environment Variables File',
  'eot': 'Embedded OpenType Font',
  'eps': 'Encapsulated PostScript',
  'epub': 'Electronic Publication eBook',
  'ex': 'Elixir Source File',
  'exe': 'Windows Executable',
  'exs': 'Elixir Script',
  'f4v': 'Flash MP4 Video',
  'fb2': 'FictionBook eBook',
  'fbx': 'Autodesk FBX 3D Model',
  'fish': 'Fish Shell Script',
  'fla': 'Adobe Animate Project',
  'flac': 'Free Lossless Audio Codec',
  'flv': 'Flash Video',
  'fnt': 'Windows Font File',
  'fon': 'Generic Font File',
  'gba': 'Game Boy Advance ROM',
  'gem': 'RubyGem Package',
  'geojson': 'GeoJSON Geographic Data',
  'gif': 'Graphics Interchange Format',
  'gitignore': 'Git Ignore Rules',
  'glb': 'Binary glTF 3D Model',
  'gltf': 'GL Transmission Format 3D Model',
  'go': 'Go Source File',
  'gpg': 'GNU Privacy Guard File',
  'gradle': 'Gradle Build Script',
  'gz': 'Gzip Compressed Archive',
  'h': 'C/C++ Header File',
  'h5': 'HDF5 Scientific Data',
  'handlebars': 'Handlebars Template',
  'hbs': 'Handlebars Template',
  'hdf5': 'HDF5 Scientific Data',
  'heic': 'High Efficiency Image Container',
  'heif': 'High Efficiency Image Format',
  'hlp': 'Windows Help File',
  'hpp': 'C++ Header File',
  'hs': 'Haskell Source File',
  'htm': 'HyperText Markup Language',
  'html': 'HyperText Markup Language',
  'ibooks': 'Apple iBooks eBook',
  'icns': 'Apple Icon Image',
  'ico': 'Windows Icon',
  'ics': 'iCalendar File',
  'img': 'Disk Image',
  'indd': 'Adobe InDesign Document',
  'inf': 'Setup Information File',
  'info': 'Information File',
  'ini': 'Initialization Configuration',
  'ipynb': 'Jupyter Notebook',
  'iso': 'ISO Optical Disc Image',
  'jar': 'Java Archive',
  'java': 'Java Source File',
  'jfif': 'JPEG File Interchange Format',
  'jpe': 'JPEG Image',
  'jpeg': 'JPEG Image',
  'jpg': 'JPEG Image',
  'js': 'JavaScript File',
  'json': 'JavaScript Object Notation',
  'json5': 'JSON5 Data File',
  'jsonc': 'JSON with Comments',
  'jsonl': 'JSON Lines Data',
  'jsp': 'JavaServer Page',
  'jsx': 'JavaScript XML (React)',
  'jxl': 'JPEG XL Image',
  'key': 'Keynote Presentation / Key File',
  'ksh': 'KornShell Script',
  'kt': 'Kotlin Source File',
  'kts': 'Kotlin Script',
  'less': 'Less Stylesheet',
  'lisp': 'Lisp Source File',
  'lnk': 'Windows Shortcut',
  'lock': 'Lock File',
  'log': 'Log File',
  'lproj': 'macOS Localization Bundle',
  'lua': 'Lua Script',
  'lz4': 'LZ4 Compressed Archive',
  'lzma': 'LZMA Compressed Archive',
  'm': 'Objective-C / MATLAB Source',
  'm2ts': 'MPEG-2 Transport Stream Video',
  'm2v': 'MPEG-2 Video',
  'm3u': 'Media Playlist',
  'm3u8': 'UTF-8 Media Playlist (HLS)',
  'm4a': 'MPEG-4 Audio',
  'm4b': 'MPEG-4 Audiobook',
  'm4r': 'iPhone Ringtone',
  'm4v': 'MPEG-4 Video',
  'map': 'Source Map File',
  'markdown': 'Markdown Document',
  'mbox': 'Mailbox Email Archive',
  'md': 'Markdown Document',
  'mdb': 'Microsoft Access Database',
  'mdx': 'MDX Markdown Document',
  'mid': 'MIDI Audio',
  'midi': 'MIDI Audio',
  'mjs': 'ES Module JavaScript File',
  'mkd': 'Markdown Document',
  'mkv': 'Matroska Video',
  'mm': 'Objective-C++ Source',
  'mobi': 'Mobipocket eBook',
  'mov': 'QuickTime Movie',
  'mp2': 'MPEG-2 Audio',
  'mp3': 'MP3 Audio',
  'mp4': 'MPEG-4 Video',
  'mpe': 'MPEG Video',
  'mpeg': 'MPEG Video',
  'mpg': 'MPEG Video',
  'mpp': 'Microsoft Project Plan',
  'msg': 'Outlook Mail Message',
  'msi': 'Windows Installer Package',
  'mts': 'AVCHD Transport Stream Video',
  'ndjson': 'Newline-Delimited JSON',
  'nds': 'Nintendo DS ROM',
  'nef': 'Nikon Electronic Format RAW',
  'nes': 'Nintendo Entertainment System ROM',
  'nfo': 'Info Text File',
  'nib': 'macOS Interface Builder File',
  'nix': 'Nix Expression File',
  'npy': 'NumPy Array Data',
  'npz': 'Compressed NumPy Archive',
  'obj': 'Wavefront 3D Object',
  'odb': 'OpenDocument Database',
  'odp': 'OpenDocument Presentation',
  'ods': 'OpenDocument Spreadsheet',
  'odt': 'OpenDocument Text',
  'oga': 'Ogg Audio',
  'ogg': 'Ogg Vorbis Audio',
  'ogv': 'Ogg Video',
  'opus': 'Opus Audio',
  'orf': 'Olympus RAW Image',
  'ost': 'Outlook Offline Data File',
  'otf': 'OpenType Font',
  'ova': 'Open Virtual Appliance',
  'ovf': 'Open Virtualization Format',
  'p12': 'PKCS #12 Certificate',
  'pages': 'Apple Pages Document',
  'parquet': 'Apache Parquet Columnar Data',
  'part': 'Partial Download File',
  'partial': 'Partial Download File',
  'pdb': 'Program Database',
  'pdf': 'Portable Document Format',
  'pef': 'Pentax Electronic Format RAW',
  'pem': 'Privacy-Enhanced Mail Certificate',
  'pfx': 'PKCS #12 Certificate',
  'pgp': 'Pretty Good Privacy File',
  'php': 'PHP Script',
  'pickle': 'Python Pickle Data',
  'pkg': 'macOS Installer Package',
  'pkl': 'Python Pickle Data',
  'pl': 'Perl Script',
  'plist': 'Apple Property List',
  'pm': 'Perl Module',
  'png': 'Portable Network Graphics',
  'po': 'Portable Object Translation',
  'pot': 'PowerPoint / Translation Template',
  'potx': 'Microsoft PowerPoint Template',
  'pps': 'Microsoft PowerPoint Show',
  'ppsx': 'Microsoft PowerPoint Show',
  'ppt': 'Microsoft PowerPoint Presentation',
  'pptm': 'Microsoft PowerPoint Macro Presentation',
  'pptx': 'Microsoft PowerPoint Presentation',
  'properties': 'Properties Configuration',
  'ps': 'PostScript Document',
  'ps1': 'PowerShell Script',
  'psd': 'Adobe Photoshop Document',
  'psd1': 'PowerShell Data File',
  'psm1': 'PowerShell Module',
  'pst': 'Outlook Personal Data File',
  'pub': 'Microsoft Publisher Document',
  'pvm': 'Parallels Virtual Machine',
  'py': 'Python Script',
  'pyc': 'Python Compiled Bytecode',
  'pyi': 'Python Type Stub',
  'pyw': 'Python Windows Script',
  'qt': 'QuickTime Movie',
  'r': 'R Script',
  'raf': 'Fujifilm RAW Image',
  'rar': 'RAR Archive',
  'raw': 'RAW Camera Image',
  'rb': 'Ruby Source File',
  'rdf': 'Resource Description Framework',
  'reg': 'Windows Registry File',
  'rm': 'RealMedia Video',
  'rmvb': 'RealMedia Variable Bitrate Video',
  'rom': 'ROM Image',
  'rpm': 'RPM Software Package',
  'rs': 'Rust Source File',
  'rss': 'RSS Feed',
  'rst': 'reStructuredText Document',
  'rtf': 'Rich Text Format',
  'rw2': 'Panasonic RAW Image',
  'sass': 'Sass Stylesheet',
  'scala': 'Scala Source File',
  'scss': 'SCSS Stylesheet',
  'sh': 'Shell Script',
  'sln': 'Visual Studio Solution',
  'sol': 'Solidity Smart Contract',
  'sql': 'Structured Query Language',
  'sqlite': 'SQLite Database',
  'sqlite3': 'SQLite Database',
  'srt': 'SubRip Subtitle',
  'srw': 'Samsung RAW Image',
  'ssa': 'SubStation Alpha Subtitle',
  'step': 'STEP 3D CAD Model',
  'stl': 'Stereolithography 3D Model',
  'sub': 'Subtitle File',
  'svelte': 'Svelte Component',
  'svg': 'Scalable Vector Graphics',
  'swf': 'Shockwave Flash',
  'swift': 'Swift Source File',
  'swp': 'Swap File',
  'sys': 'Windows System File',
  'tar': 'Tape Archive',
  'tbz': 'Bzip2 Compressed Tar Archive',
  'tbz2': 'Bzip2 Compressed Tar Archive',
  'tcsh': 'TENEX C Shell Script',
  'tex': 'LaTeX Document',
  'text': 'Plain Text Document',
  'tga': 'Truevision TGA Image',
  'tgz': 'Gzip Compressed Tar Archive',
  'tif': 'Tagged Image File Format',
  'tiff': 'Tagged Image File Format',
  'tmp': 'Temporary File',
  'toml': 'TOML Configuration',
  'torrent': 'BitTorrent Metadata',
  'ts': 'TypeScript File',
  'tsv': 'Tab-Separated Values',
  'tsx': 'TypeScript XML (React)',
  'ttf': 'TrueType Font',
  'twig': 'Twig Template',
  'txt': 'Plain Text Document',
  'txz': 'XZ Compressed Tar Archive',
  'vb': 'Visual Basic Source',
  'vbs': 'VBScript File',
  'vcf': 'vCard Contact',
  'vcs': 'vCalendar Event',
  'vdi': 'VirtualBox Disk Image',
  'vmdk': 'VMware Virtual Disk',
  'vob': 'DVD Video Object',
  'vsd': 'Microsoft Visio Drawing',
  'vtt': 'WebVTT Subtitle',
  'vue': 'Vue Component',
  'war': 'Java Web Application Archive',
  'wav': 'Waveform Audio File',
  'webm': 'WebM Video',
  'webp': 'WebP Image',
  'wma': 'Windows Media Audio',
  'wmf': 'Windows Metafile',
  'wmv': 'Windows Media Video',
  'woff': 'Web Open Font Format',
  'woff2': 'Web Open Font Format 2',
  'wv': 'WavPack Lossless Audio',
  'xaml': 'XAML Markup File',
  'xcf': 'GIMP Image Document',
  'xib': 'macOS Interface Builder XML',
  'xls': 'Microsoft Excel Spreadsheet',
  'xlsm': 'Microsoft Excel Macro Spreadsheet',
  'xlsx': 'Microsoft Excel Spreadsheet',
  'xlt': 'Microsoft Excel Template',
  'xltx': 'Microsoft Excel Template',
  'xml': 'Extensible Markup Language',
  'xps': 'XML Paper Specification',
  'xsd': 'XML Schema Definition',
  'xsl': 'XSLT Stylesheet',
  'xspf': 'XML Shareable Playlist',
  'xz': 'XZ Compressed Archive',
  'yaml': 'YAML Configuration',
  'yml': 'YAML Configuration',
  'zig': 'Zig Source File',
  'zip': 'ZIP Archive',
  'zsh': 'Zsh Shell Script',
  'zst': 'Zstandard Compressed Archive',
  'zstd': 'Zstandard Compressed Archive',
};

var BADGE_PALETTE = [
  '#2b6cb0', // cobalt blue
  '#1f7a5c', // emerald
  '#6b21a8', // deep violet
  '#c2410c', // burnt orange
  '#be123c', // crimson
  '#0f766e', // teal
  '#4338ca', // indigo
  '#a16207', // ochre
  '#9d174d', // berry
  '#1d4ed8', // royal blue
  '#15803d', // forest green
  '#475569', // slate
];

var fallbackSvgCache = new Map();

function escapeXml(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function normalizeExtension(raw) {
  return String(raw == null ? '' : raw).trim().replace(/^\.+/, '').toLowerCase();
}

function hashString(text) {
  var hash = 2166136261;
  for (var i = 0; i < text.length; i += 1) {
    hash ^= text.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

export function badgeColorForExtension(ext) {
  var normalized = normalizeExtension(ext);
  if (!normalized) return BADGE_PALETTE[BADGE_PALETTE.length - 1];
  return BADGE_PALETTE[hashString(normalized) % BADGE_PALETTE.length];
}

function estimateLineWidthUnits(text) {
  var units = 0;
  for (var i = 0; i < text.length; i += 1) {
    var ch = text.charAt(i);
    if (ch === 'W' || ch === 'M') units += 0.88;
    else if (ch === 'I' || ch === '1' || ch === 'J' || ch === 'L' || ch === '.' || ch === '-' || ch === '_') units += 0.44;
    else units += 0.66;
  }
  return Math.max(units, 0.66);
}

function computeFontSize(lines, maxInnerWidth, maxSize) {
  var maxUnits = 0;
  for (var i = 0; i < lines.length; i += 1) {
    var u = estimateLineWidthUnits(lines[i]);
    if (u > maxUnits) maxUnits = u;
  }
  var fitted = Math.floor(maxInnerWidth / maxUnits);
  return Math.max(17, Math.min(maxSize, fitted));
}

export function layoutBadgeLines(ext) {
  var label = normalizeExtension(ext).toUpperCase();
  if (!label) return { lines: ['?'], fontSize: 42 };
  if (label.length <= 4) {
    var maxSingle = label.length <= 1 ? 46 : label.length === 2 ? 40 : label.length === 3 ? 33 : 27;
    return {
      lines: [label],
      fontSize: computeFontSize([label], 74, maxSingle),
    };
  }
  var display = label.length > 8 ? (label.slice(0, 7) + '…') : label;
  var splitAt = Math.ceil(display.length / 2);
  var line1 = display.slice(0, splitAt);
  var line2 = display.slice(splitAt);
  var lines = [line1, line2];
  return {
    lines: lines,
    fontSize: computeFontSize(lines, 74, 30),
  };
}

export function generateFallbackTypeSvg(ext) {
  var normalized = normalizeExtension(ext);
  var color = badgeColorForExtension(normalized);
  var layout = layoutBadgeLines(normalized);
  var fontFamily = 'ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, Helvetica, Arial, sans-serif';
  var ys = layout.lines.length === 1 ? [51] : [36, 66];
  var textMarkup = layout.lines.map(function (line, idx) {
    return (
      '<text x="50" y="' + ys[idx] + '" dy="0.35em" text-anchor="middle" ' +
      'font-family="' + fontFamily + '" font-size="' + layout.fontSize + '" ' +
      'font-weight="800" fill="' + color + '">' + escapeXml(line) + '</text>'
    );
  }).join('');
  return (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">' +
    '<rect width="100" height="100" fill="#fff"/>' +
    '<path d="M100 100H0V0h100v100zM9.7 90h80.7V10H9.7" fill="' + color + '"/>' +
    textMarkup +
    '</svg>'
  );
}

export function generateFallbackTypeSvgDataUri(ext) {
  var normalized = normalizeExtension(ext);
  var cached = fallbackSvgCache.get(normalized);
  if (cached) return cached;
  var svg = generateFallbackTypeSvg(normalized);
  var uri = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
  fallbackSvgCache.set(normalized, uri);
  return uri;
}

export function clearFallbackTypeSvgCache() {
  fallbackSvgCache.clear();
}

export function formatTypeTooltip(typeLabel, kind) {
  var normalized = normalizeExtension(typeLabel);
  if (kind === 'folder' || (!kind && normalized === 'folder')) {
    return 'Folder';
  }
  if (!normalized || normalized === 'file') {
    return 'File (No Extension)';
  }
  var upper = normalized.toUpperCase();
  var description = TYPE_DESCRIPTIONS[normalized];
  if (description) {
    return '.' + upper + ' (' + description + ')';
  }
  return '.' + upper + ' File';
}

export function resolveTypeIcon(rowOrTypeLabel, kind) {
  var rawType = rowOrTypeLabel && typeof rowOrTypeLabel === 'object' ? rowOrTypeLabel.type_label : rowOrTypeLabel;
  var resolvedKind = rowOrTypeLabel && typeof rowOrTypeLabel === 'object' ? rowOrTypeLabel.kind : kind;
  var normalized = normalizeExtension(rawType);
  var tooltip = formatTypeTooltip(rawType, resolvedKind);

  if (resolvedKind === 'folder' || (!resolvedKind && normalized === 'folder')) {
    return {
      src: TYPE_ICON_BASE_URL + FOLDER_TYPE_ICON,
      tooltip: tooltip,
      label: 'folder',
      isGenerated: false,
    };
  }
  if (!normalized || normalized === 'file') {
    return {
      src: TYPE_ICON_BASE_URL + EXTENSIONLESS_TYPE_ICON,
      tooltip: tooltip,
      label: 'file',
      isGenerated: false,
    };
  }
  var vendored = Object.prototype.hasOwnProperty.call(VENDORED_TYPE_ICONS, normalized)
    ? VENDORED_TYPE_ICONS[normalized]
    : '';
  if (vendored) {
    return {
      src: TYPE_ICON_BASE_URL + vendored,
      tooltip: tooltip,
      label: normalized,
      isGenerated: false,
    };
  }
  return {
    src: generateFallbackTypeSvgDataUri(normalized),
    tooltip: tooltip,
    label: normalized,
    isGenerated: true,
  };
}
