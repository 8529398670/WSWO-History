#!/usr/bin/env node
// Holds every built-in theme in static/js/theme.js to a readable contrast: the
// same maths and pairs the Appearance screen checks (Theme.check), so a color
// added to one cannot quietly fail. Run by the tests, or on its own:
// node scripts/check_themes.js
const fs = require( "fs" );
const path = require( "path" );
const vm = require( "vm" );

// An argument is a JSON list of brands (server/brand: what /js/brand.js
// defines), and each one's Mono theme is checked too: TestEveryAccentIsReadable
// passes every palette color.
const source = fs.readFileSync( path.join( __dirname , ".." , "static" , "js" , "theme.js" ) , "utf8" );
function load( brand ) {
  const page = {
    document: { documentElement: { setAttribute() {} , removeAttribute() {} , style: { setProperty() {} } } },
    window: { localStorage: { getItem() { return ""; } } },
  };
  if ( brand ) page.Brand = brand;
  vm.createContext( page );
  vm.runInContext( source + "\nglobalThis.Theme = Theme;" , page );
  return page.Theme;
}

// Each built-in theme as it starts, and switched to the mode it keeps its
// other colors for (WSU's dark).
const looks = [];
function add( Theme , theme , prefix ) {
  looks.push( { Theme: Theme , label: prefix + theme.id , theme: theme } );
  Object.keys( Theme.modes ).forEach( ( mode ) => {
    if ( theme[ mode ] ) looks.push( { Theme: Theme , label: prefix + theme.id + " (" + mode + ")" , theme: Theme.setMode( Theme.copy( theme ) , mode ) } );
  } );
}
const Theme = load( null );
Theme.builtIn.forEach( ( theme ) => add( Theme , theme , "" ) );
const brands = process.argv[ 2 ] ? JSON.parse( process.argv[ 2 ] ) : [];
brands.forEach( ( brand ) => {
  const Branded = load( brand );
  add( Branded , Branded.builtIn.find( ( theme ) => theme.id === "mono" ) , "accent " + brand.accent + ": " );
} );

let failed = 0;
looks.forEach( ( { Theme , label , theme } ) => {
  Theme.check( theme ).forEach( ( pair ) => {
    failed += 1;
    const colors = Theme.colors( theme );
    console.error( label + ": " + pair.name + " is " + pair.ratio.toFixed( 2 ) + " (" + colors[ pair.front ] + " on " + colors[ pair.back ] + ")" );
  } );
} );
if ( failed > 0 ) process.exit( 1 );
console.log( "ok: " + Theme.builtIn.length + " themes" + ( brands.length ? ", " + brands.length + " accents" : "" ) );
