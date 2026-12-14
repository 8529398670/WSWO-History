"""This app's look before anyone picks a theme: one accent color and a
monogram icon made from the app's name. Go's twin is server/brand.

Nothing here is a file to replace. The icon, favicon.ico, the home-screen
icons, the web manifest and /js/brand.js are all worked out from app.name,
app.accent and app.initials in config.yaml (app/routes/brand.py serves them),
so a new app has its own icon and color from its first run, and changing
those settings changes every one of them on the next page load. An app with a
real logo puts a square static/icon.png (512px or larger) in place and every
one of them shows that instead.

The accent is also the Mono theme's main color (theme.js reads it from
/js/brand.js), so in Mono the tab icon and the buttons on the page match.

Everything is drawn here, in plain Python, so the app needs no imaging
library: the letters are Go Bold's outlines (app/core/brand_glyphs.py), filled
the way golang.org/x/image/vector fills them, and written as PNG with zlib.
"""
from __future__ import annotations

import base64
import json
import math
import re
import struct
import unicodedata
import zlib
from dataclasses import asdict , dataclass

from app.core.brand_glyphs import GLYPHS , UNITS_PER_EM

# The looks app.look picks between. style1 is the default.
LOOK_STYLE1 = "style1"
LOOK_STYLE2 = "style2"

# The accents an app gets when app.accent is empty, one list per look, picked
# by a hash of app.name. The same lists as Go's, so an app gets the same color
# in either language.
PALETTES = {
    # style1's accents, each dark enough that its own deep shade reads on it and
    # light enough that near-black text does.
    LOOK_STYLE1: (
        "#f28fb3" ,  # rose
        "#f7a072" ,  # peach
        "#f2c14e" ,  # butter
        "#7ccf9e" ,  # mint
        "#7ab8ef" ,  # sky
        "#a99af0" ,  # lavender
        "#d898e6" ,  # lilac
        "#f4938a" ,  # coral
        "#6ccfc6" ,  # teal
        "#97a7f5" ,  # periwinkle
    ) ,
    # style2's accents, deep enough that white reads on them.
    LOOK_STYLE2: (
        "#4338ca" ,  # indigo
        "#1d4ed8" ,  # blue
        "#0369a1" ,  # ocean
        "#0f766e" ,  # teal
        "#15803d" ,  # green
        "#a16207" ,  # amber
        "#b93c0a" ,  # orange
        "#be123c" ,  # rose
        "#a21caf" ,  # magenta
        "#7c3aed" ,  # violet
    ) ,
}

ACCENT_PATTERN = re.compile( r"#[0-9a-fA-F]{6}" )
INITIALS_PATTERN = re.compile( r"[A-Za-z0-9]{1,3}" )


@dataclass( frozen=True )
class Brand:
    """Everything worked out from the four settings."""

    name: str
    initials: str
    # The main color: the icon's ground and the Mono theme's accent in
    # both modes.
    accent: str
    # app.look: style1 or style2. brand.js sets it on <html> as data-look,
    # which style.css reads.
    look: str
    # The initials on the icon. Style1: the accent's own deep shade. Style2:
    # white, or near-black on an accent too light for white.
    ink: str
    # The Mono theme's second color in light and dark mode. Style1: the
    # accent's hue, a shade deeper for a light page and lighter for a dark
    # one. Style2: a slate grey with a little of the accent in it, so the page
    # stays neutral and the accent is the one color on it. The brand tests
    # hold every palette color to theme.js's checks.
    second: str
    second_dark: str

    def script( self ) -> bytes:
        """/js/brand.js. json.dumps with the <, > and & escaped, so the name
        cannot close the script."""
        data = json.dumps( asdict( self ) , separators=( "," , ":" ) )
        data = data.replace( "<" , "\\u003c" ).replace( ">" , "\\u003e" ).replace( "&" , "\\u0026" )
        return (
            "// The app's accent, monogram and look (app/core/brand.py), read by theme.js.\n"
            f"const Brand = {data};\n"
            'document.documentElement.setAttribute( "data-look" , Brand.look );\n'
        ).encode()


def from_settings( name: str , accent: str = "" , initials: str = "" , look: str = "" ) -> Brand:
    """The brand. accent, initials and look are the settings as written;
    empty means worked out from name, and the style1 look."""
    name = name.strip()
    look = LOOK_STYLE2 if look == LOOK_STYLE2 else LOOK_STYLE1
    accent = ( accent or palette_accent( name , look ) ).lower()
    initials = ( initials or initials_of( name ) ).upper()
    if look == LOOK_STYLE2:
        ink , second , second_dark = _ink_on( accent ) , _mix( accent , "#475569" , 15 ) , _mix( accent , "#94a3b8" , 15 )
    else:
        ink , second , second_dark = _deepen( accent , 7 ) , _deepen( accent , 1.5 ) , _mix( "#ffffff" , accent , 35 )
    return Brand(
        name=name ,
        initials=initials ,
        accent=accent ,
        look=look ,
        ink=ink ,
        second=second ,
        second_dark=second_dark ,
    )


def palette_accent( name: str , look: str = LOOK_STYLE1 ) -> str:
    """The look's palette color for this name, by FNV-32a like Go's: the same
    name always gets the same color, in either language."""
    palette = PALETTES.get( look , PALETTES[ LOOK_STYLE1 ] )
    value = 0x811C9DC5
    for byte in name.strip().lower().encode():
        value = ( ( value ^ byte ) * 0x01000193 ) & 0xFFFFFFFF
    return palette[ value % len( palette ) ]


def initials_of( name: str ) -> str:
    """The first letters of the name's first two words, where a capital
    inside a word starts a new one: "Todo board" and "TodoBoard" are both TB,
    "inventory" is I. A letter outside A-Z is written without its accent (É
    is E); a word that starts with one that has no such form is skipped. A
    name with none left is "A"."""
    words: list[ str ] = []
    current = ""
    previous = ""
    for char in name:
        letter = char.isalpha() or char.isdigit()
        starts = letter and char.isupper() and previous.islower()
        if ( not letter or starts ) and current:
            words.append( current )
            current = ""
        if letter:
            current += char
        previous = char
    if current:
        words.append( current )
    result = ""
    for word in words:
        plain = _plain( word[ 0 ] )
        if plain:
            result += plain
        if len( result ) == 2:
            break
    return result or "A"


def _plain( char: str ) -> str:
    """char as A-Z or 0-9, or "" when it has no such form."""
    folded = unicodedata.normalize( "NFKD" , char.upper() )
    return "".join( one for one in folded if one in GLYPHS )[ :1 ]


def valid_accent( value: str ) -> bool:
    """Whether app.accent is usable: empty, or #rrggbb."""
    return value == "" or ACCENT_PATTERN.fullmatch( value ) is not None


def valid_initials( value: str ) -> bool:
    """Whether app.initials is usable: empty, or one to three of A-Z and
    0-9 -- the letters the icon has outlines for."""
    return value == "" or INITIALS_PATTERN.fullmatch( value ) is not None


# Colors, as theme.js works them out.


def _rgb( color: str ) -> tuple[ int , int , int ]:
    value = int( color.lstrip( "#" ) , 16 )
    return ( value >> 16 & 0xFF , value >> 8 & 0xFF , value & 0xFF )


def _mix( over: str , under: str , percent: float ) -> str:
    """percent of over, the rest under, like theme.js mix."""
    a , b = _rgb( over ) , _rgb( under )
    mixed = [ math.floor( a[ i ] * percent / 100 + b[ i ] * ( 100 - percent ) / 100 + 0.5 ) for i in range( 3 ) ]
    return "#%02x%02x%02x" % tuple( mixed )


def _luminance( color: str ) -> float:
    """WCAG relative luminance, as in theme.js."""
    total = 0.0
    for weight , channel in zip( ( 0.2126 , 0.7152 , 0.0722 ) , _rgb( color ) ):
        value = channel / 255
        value = value / 12.92 if value <= 0.03928 else ( ( value + 0.055 ) / 1.055 ) ** 2.4
        total += weight * value
    return total


def contrast( first: str , second: str ) -> float:
    a , b = _luminance( first ) , _luminance( second )
    return ( max( a , b ) + 0.05 ) / ( min( a , b ) + 0.05 )


def valid_look( value: str ) -> bool:
    """app.look is usable: empty, style1 or style2."""
    return value in ( "" , LOOK_STYLE1 , LOOK_STYLE2 )


def _deepen( color: str , ratio: float ) -> str:
    """color mixed toward near-black until it has at least ratio contrast
    with the color itself."""
    result = color
    for percent in range( 0 , 101 , 2 ):
        result = _mix( "#16121c" , color , percent )
        if contrast( result , color ) >= ratio:
            break
    return result


def _ink_on( color: str ) -> str:
    """White when it reads on color, else near-black."""
    return "#ffffff" if contrast( "#ffffff" , color ) >= 4.5 else "#16121c"


# The icon is drawn in a 1000-unit square, then scaled to each size.

CANVAS = 1000
# A path is a list of (op, points): op is M, L, Q or C, points flat x, y pairs.
Path = list[ tuple[ str , tuple[ float , ... ] ] ]


def _background( rounded: bool ) -> Path:
    """The icon's ground: a rounded square, or the whole square for the
    home-screen icon, which the phone rounds itself."""
    if not rounded:
        return [ ( "M" , ( 0 , 0 ) ) , ( "L" , ( CANVAS , 0 ) ) , ( "L" , ( CANVAS , CANVAS ) ) , ( "L" , ( 0 , CANVAS ) ) ]
    r = 230
    h = r * 0.4477  # 1 - 0.5523: a quarter circle as a cubic
    c = CANVAS
    return [
        ( "M" , ( r , 0 ) ) ,
        ( "L" , ( c - r , 0 ) ) ,
        ( "C" , ( c - h , 0 , c , h , c , r ) ) ,
        ( "L" , ( c , c - r ) ) ,
        ( "C" , ( c , c - h , c - h , c , c - r , c ) ) ,
        ( "L" , ( r , c ) ) ,
        ( "C" , ( h , c , 0 , c - h , 0 , c - r ) ) ,
        ( "L" , ( 0 , r ) ) ,
        ( "C" , ( 0 , h , h , 0 , r , 0 ) ) ,
    ]


def _letters( initials: str ) -> Path:
    """The initials' outlines, centered on their ink: one letter large, two
    or three smaller so they still fit inside the rounded corners."""
    size = { 1: 600 , 2: 470 , 3: 360 }.get( len( initials ) , 360 )
    scale = size / UNITS_PER_EM
    pen = 0.0
    raw: Path = []
    for char in initials:
        if char not in GLYPHS:
            continue
        advance , data = GLYPHS[ char ]
        tokens = data.split()
        index = 0
        while index < len( tokens ):
            op = tokens[ index ][ 0 ]
            numbers = [ tokens[ index ][ 1: ] ] + tokens[ index + 1:index + { "M": 2 , "L": 2 , "Q": 4 }[ op ] ]
            index += { "M": 2 , "L": 2 , "Q": 4 }[ op ]
            values = [ float( n ) * scale for n in numbers ]
            for at in range( 0 , len( values ) , 2 ):
                values[ at ] += pen
            raw.append( ( op , tuple( values ) ) )
        pen += advance * scale
    if not raw:
        return []
    xs = [ p[ at ] for _ , p in raw for at in range( 0 , len( p ) , 2 ) ]
    ys = [ p[ at ] for _ , p in raw for at in range( 1 , len( p ) , 2 ) ]
    shift_x = CANVAS / 2 - ( min( xs ) + max( xs ) ) / 2
    shift_y = CANVAS / 2 - ( min( ys ) + max( ys ) ) / 2
    return [
        ( op , tuple( v + ( shift_x if at % 2 == 0 else shift_y ) for at , v in enumerate( points ) ) )
        for op , points in raw
    ]


def _d( shape: Path ) -> str:
    """The path as an SVG path's d attribute."""
    parts = []
    for index , ( op , points ) in enumerate( shape ):
        if op == "M" and index > 0:
            parts.append( "Z" )
        parts.append( op + " ".join( f"{value:.1f}" for value in points ) )
    return "".join( parts ) + "Z"


def _contours( shape: Path , scale: float ) -> list[ list[ tuple[ float , float ] ] ]:
    """The path flattened to closed polygons in pixels."""
    contours: list[ list[ tuple[ float , float ] ] ] = []
    for op , raw in shape:
        p = [ value * scale for value in raw ]
        if op == "M":
            contours.append( [ ( p[ 0 ] , p[ 1 ] ) ] )
            continue
        start = contours[ -1 ][ -1 ]
        if op == "L":
            contours[ -1 ].append( ( p[ 0 ] , p[ 1 ] ) )
            continue
        if op == "Q":
            controls = [ start , ( p[ 0 ] , p[ 1 ] ) , ( p[ 2 ] , p[ 3 ] ) ]
        else:
            controls = [ start , ( p[ 0 ] , p[ 1 ] ) , ( p[ 2 ] , p[ 3 ] ) , ( p[ 4 ] , p[ 5 ] ) ]
        bend = max(
            math.hypot( a[ 0 ] - 2 * b[ 0 ] + c[ 0 ] , a[ 1 ] - 2 * b[ 1 ] + c[ 1 ] )
            for a , b , c in zip( controls , controls[ 1: ] , controls[ 2: ] )
        )
        steps = max( 1 , math.ceil( math.sqrt( bend * 16 ) ) )
        for step in range( 1 , steps + 1 ):
            t = step / steps
            points = controls
            while len( points ) > 1:
                points = [ ( a[ 0 ] + ( b[ 0 ] - a[ 0 ] ) * t , a[ 1 ] + ( b[ 1 ] - a[ 1 ] ) * t ) for a , b in zip( points , points[ 1: ] ) ]
            contours[ -1 ].append( points[ 0 ] )
    return contours


def _coverage( shape: Path , size: int ) -> list[ float ]:
    """How much of each pixel the path covers, 0 to 1, row by row: the
    signed-area accumulation golang.org/x/image/vector uses."""
    buffer = [ 0.0 ] * ( size * size + 1 )
    for contour in _contours( shape , size / CANVAS ):
        for ( ax , ay ) , ( bx , by ) in zip( contour , contour[ 1: ] + contour[ :1 ] ):
            direction = 1.0
            if ay > by:
                direction , ax , ay , bx , by = -1.0 , bx , by , ax , ay
            if by - ay <= 0.000001:
                continue
            dxdy = ( bx - ax ) / ( by - ay )
            x = ax
            y = math.floor( ay )
            y_max = min( math.ceil( by ) , size )
            while y < y_max:
                dy = min( y + 1 , by ) - max( y , ay )
                x_next = x + dy * dxdy
                if y < 0:
                    x = x_next
                    y += 1
                    continue
                row = y * size
                d = dy * direction
                x0 , x1 = ( x , x_next ) if x <= x_next else ( x_next , x )
                x0i = int( x0 )
                x0_floor = float( x0i )
                x1i = math.ceil( x1 )

                def add( column: int , amount: float ) -> None:
                    column = min( max( column , 0 ) , size )
                    buffer[ row + column ] += amount

                if x1i <= x0i + 1:
                    xmf = 0.5 * ( x + x_next ) - x0_floor
                    add( x0i , d - d * xmf )
                    add( x0i + 1 , d * xmf )
                else:
                    s = 1 / ( x1 - x0 )
                    x0f = x0 - x0_floor
                    a0 = 0.5 * s * ( 1 - x0f ) * ( 1 - x0f )
                    x1f = x1 - x1i + 1
                    am = 0.5 * s * x1f * x1f
                    add( x0i , d * a0 )
                    if x1i == x0i + 2:
                        add( x0i + 1 , d * ( 1 - a0 - am ) )
                    else:
                        a1 = s * ( 1.5 - x0f )
                        add( x0i + 1 , d * ( a1 - a0 ) )
                        for column in range( x0i + 2 , x1i - 1 ):
                            add( column , d * s )
                        a2 = a1 + s * ( x1i - x0i - 3 )
                        add( x1i - 1 , d * ( 1 - a2 - am ) )
                    add( x1i , d * am )
                x = x_next
                y += 1
    result = [ 0.0 ] * ( size * size )
    total = 0.0
    for index in range( size * size ):
        total += buffer[ index ]
        result[ index ] = min( abs( total ) , 1.0 )
    return result


def _render( layers: list[ tuple[ Path , str ] ] , size: int ) -> bytes:
    """RGBA rows (not premultiplied, as PNG stores them), each path filled
    over the last in its color. Mixed premultiplied, so a half-covered edge
    pixel keeps its full color at half strength rather than going dark."""
    mixed = [ 0.0 ] * ( size * size * 4 )
    for shape , color in layers:
        if not shape:
            continue
        paint = ( *_rgb( color ) , 255 )
        for index , cover in enumerate( _coverage( shape , size ) ):
            if cover <= 0:
                continue
            at = index * 4
            keep = 1 - cover
            for channel in range( 4 ):
                mixed[ at + channel ] = paint[ channel ] * cover + mixed[ at + channel ] * keep
    pixels = bytearray( size * size * 4 )
    for at in range( 0 , len( mixed ) , 4 ):
        alpha = mixed[ at + 3 ]
        if alpha <= 0:
            continue
        for channel in range( 3 ):
            pixels[ at + channel ] = min( 255 , int( mixed[ at + channel ] * 255 / alpha + 0.5 ) )
        pixels[ at + 3 ] = int( alpha + 0.5 )
    return bytes( pixels )


def png( rgba: bytes , size: int ) -> bytes:
    """An RGBA picture, size pixels square, as a PNG."""
    stride = size * 4
    raw = b"".join( b"\x00" + rgba[ row * stride:( row + 1 ) * stride ] for row in range( size ) )

    def chunk( kind: bytes , data: bytes ) -> bytes:
        return struct.pack( ">I" , len( data ) ) + kind + data + struct.pack( ">I" , zlib.crc32( kind + data ) )

    header = struct.pack( ">IIBBBBB" , size , size , 8 , 6 , 0 , 0 , 0 )
    return b"\x89PNG\r\n\x1a\n" + chunk( b"IHDR" , header ) + chunk( b"IDAT" , zlib.compress( raw , 9 ) ) + chunk( b"IEND" , b"" )


def png_size( data: bytes ) -> int:
    """A PNG's width, or 0 when data is not a PNG."""
    if data[ :8 ] != b"\x89PNG\r\n\x1a\n" or data[ 12:16 ] != b"IHDR":
        return 0
    return struct.unpack( ">I" , data[ 16:20 ] )[ 0 ]


def ico( pictures: list[ tuple[ int , bytes ] ] ) -> bytes:
    """PNGs packed into a .ico, which every browser reads: one entry per
    (size, png), each stored as the PNG it already is."""
    head = struct.pack( "<HHH" , 0 , 1 , len( pictures ) )
    offset = 6 + 16 * len( pictures )
    entries = b""
    for side , data in pictures:
        side = 0 if side >= 256 else side
        entries += struct.pack( "<BBBBHHII" , side , side , 0 , 0 , 1 , 32 , len( data ) , offset )
        offset += len( data )
    return head + entries + b"".join( data for _ , data in pictures )


def wrap_png( data: bytes ) -> bytes:
    """An SVG that only shows a PNG: what /icon.svg answers for an app with
    its own static/icon.png, so every page can link the one name."""
    encoded = base64.b64encode( data ).decode()
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
        f'<image width="512" height="512" href="data:image/png;base64,{encoded}"/></svg>\n'
    ).encode()


def svg( brand: Brand ) -> bytes:
    """The monogram as an SVG document."""
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {CANVAS} {CANVAS}">'
        f'<path fill="{brand.accent}" d="{_d(_background(True))}"/>'
        f'<path fill="{brand.ink}" d="{_d(_letters(brand.initials))}"/></svg>\n'
    ).encode()


def picture( brand: Brand , size: int , rounded: bool = True ) -> bytes:
    """The monogram as a PNG, size pixels square. rounded False fills the
    whole square, for the home-screen icon."""
    layers = [ ( _background( rounded ) , brand.accent ) , ( _letters( brand.initials ) , brand.ink ) ]
    return png( _render( layers , size ) , size )


def manifest( brand: Brand ) -> bytes:
    return ( json.dumps( {
        "name": brand.name ,
        "short_name": brand.name ,
        "start_url": "/" ,
        "display": "standalone" ,
        "theme_color": brand.accent ,
        "background_color": "#ffffff" ,
        "icons": [
            { "src": "/icon-192.png" , "sizes": "192x192" , "type": "image/png" } ,
            { "src": "/icon-512.png" , "sizes": "512x512" , "type": "image/png" } ,
            { "src": "/icon.svg" , "sizes": "any" , "type": "image/svg+xml" } ,
        ] ,
    } , indent=2 ) + "\n" ).encode()


def build( brand: Brand , own: bytes | None = None ) -> dict[ str , tuple[ bytes , str ] ]:
    """Every file, by path: (body, content type). own is static/icon.png's
    bytes, or None for the monogram. With no imaging library to resize it,
    an own icon is sent as it is for every size and the browser scales it; a
    file that is not a PNG is ignored."""
    files: dict[ str , tuple[ bytes , str ] ] = {
        "/site.webmanifest": ( manifest( brand ) , "application/manifest+json" ) ,
        "/js/brand.js": ( brand.script() , "text/javascript; charset=utf-8" ) ,
    }
    side = png_size( own or b"" )
    if own and side:
        files[ "/favicon.ico" ] = ( ico( [ ( side , own ) ] ) , "image/x-icon" )
        files[ "/icon.svg" ] = ( wrap_png( own ) , "image/svg+xml" )
        for path in ( "/icon-192.png" , "/icon-512.png" , "/apple-touch-icon.png" ):
            files[ path ] = ( own , "image/png" )
        return files
    small = [ ( size , picture( brand , size ) ) for size in ( 16 , 32 , 48 ) ]
    files[ "/favicon.ico" ] = ( ico( small ) , "image/x-icon" )
    files[ "/icon.svg" ] = ( svg( brand ) , "image/svg+xml" )
    files[ "/icon-192.png" ] = ( picture( brand , 192 ) , "image/png" )
    files[ "/icon-512.png" ] = ( picture( brand , 512 ) , "image/png" )
    files[ "/apple-touch-icon.png" ] = ( picture( brand , 180 , rounded=False ) , "image/png" )
    return files
