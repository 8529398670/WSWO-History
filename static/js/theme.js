// How the page looks: light, dark, or another theme.
//
// Light is the default and stays it -- never the OS setting. Dark is
// Bootstrap's own dark mode (<html data-bs-theme="dark">). Light is the
// attribute being absent, and Bootstrap's color-mode script, which would
// follow prefers-color-scheme, is deliberately not included.
//
// A theme is a mode and a few colors. It can also carry its colors for the
// other mode (a light theme's "dark", a dark theme's "light"), so switching
// it between light and dark swaps them in -- see setMode(). colors() works out everything else
// the page needs from those -- text, links, borders, tints -- each pushed until
// it is readable. Its overrides replace any of the worked-out colors by name,
// and dropping one puts the readable color back.
//
// Which themes there are, and which one someone uses, is kept on their
// account (models/themes.go): their own list, or until they change something,
// the defaults an admin set, or until an admin does, the built-in ones below.
// The Appearance screen (themes_editor.js) edits both lists.
//
// The theme in use is also kept in this browser, whole, so the first paint --
// and the pages before signing in -- are already in it. The account is the
// authority: load( me ) replaces what was kept as soon as /api/me answers.
//
// This file is loaded in <head>, before the stylesheet's first paint, so a
// saved dark theme never flashes light on the way in.
//
// Brand colors live in ThemePalettes, named, whether a theme uses them or not,
// so the rest are there for whoever needs them next.
const ThemePalettes = {
  // Wright State University. Primary: green and gold. The rest are its accents.
  wsu: {
    green: "#046a38",
    gold: "#cba052",
    dark_green: "#00482b",
    deep_gold: "#ae8643",
    yellow: "#f8e08e",
    leaf: "#719949",
    beige: "#dcd59a",
    black: "#101820",
    faded_gold: "#e7e3c6",
    off_white: "#f2f1f0",
  },
  // The Ohio State University. Primary: scarlet, gray and white. Scarlet is
  // for what you press; it has shades but no tints (nothing lighter).
  osu: {
    scarlet: "#ba0c2f",
    gray: "#a7b1b7",
    white: "#ffffff",
    scarlet_dark_40: "#70071c",
    scarlet_dark_60: "#4a0513",
    gray_light_20: "#bfc6cb",
    gray_light_40: "#cfd4d8",
    gray_light_60: "#dfe3e5",
    gray_light_80: "#eff1f2",
    gray_light_90: "#f6f7f8",
    gray_dark_20: "#868e92",
    gray_dark_40: "#646a6e",
    gray_dark_60: "#3f4443",
    gray_dark_80: "#212325",
  },
};

const Theme = {
  storageKey: "theme",
  // What redraws when the theme changes: the Appearance screen.
  onChange: [],

  // The built-in themes: what everyone has until an admin saves defaults. accent
  // is the main color: what you can press. second says where you are: the
  // active nav item, headings, progress, info. background and surface are the
  // page and the cards, when the mode's will not do. Names come from
  // language.yaml (theme.preset_<id>) until a list is saved; a saved list keeps
  // its own names.
  //
  // Every one has colors for both modes: the ones it starts in, and the other
  // mode's under its name, which the Light/Dark switch swaps in (setMode).
  // Default comes first and starts light: it is what a new browser shows.
  //
  // A theme added after the first ones carries since: one more than the
  // highest so far. A saved list remembers the highest it has seen
  // (builtInsSeen), and withNewBuiltIns adds any newer one to it, so a new
  // theme reaches people who already made their own list. Never reuse or
  // lower a since; moving a theme in this list does not move it in saved ones.
  builtIn: [
    { id: "default" , mode: "light" , accent: "#1f5fd6" , second: "#0b7a75" , overrides: { rowEven: "#edf2fb" } ,
      dark: { accent: "#6ea0ff" , second: "#5fd3c4" , overrides: { rowEven: "#222b38" } } },
    // Mono is the app's own color (server/brand, from app.accent in
    // config.yaml, served as /js/brand.js) in both modes, so the page matches
    // the tab icon. A page without brand.js has no Mono.
    ...( typeof Brand === "object"
      ? [ { id: "mono" , since: 4 , mode: "light" , accent: Brand.accent , second: Brand.second ,
            dark: { accent: Brand.accent , second: Brand.second_dark } } ]
      : [] ),
    { id: "ocean" , mode: "light" , accent: "#0b7285" , second: "#bd5418" , background: "#eef6f8" , surface: "#ffffff" , overrides: { rowEven: "#e6f2f5" } ,
      dark: { accent: "#3bc9db" , second: "#ff922b" , background: "#0b1a1f" , surface: "#12262d" , overrides: { rowEven: "#183540" } } },
    { id: "forest" , mode: "light" , accent: "#28843b" , second: "#8a6a12" , background: "#f1f6ef" , surface: "#ffffff" , overrides: { rowEven: "#eaf3e7" } ,
      dark: { accent: "#69db7c" , second: "#e0b84c" , background: "#0f1a12" , surface: "#17251a" , overrides: { rowEven: "#1f3324" } } },
    { id: "sepia" , mode: "light" , accent: "#9c5a1c" , second: "#2f6f6a" , background: "#f6f0e4" , surface: "#fbf7ef" , overrides: { rowEven: "#f2e8d6" } ,
      dark: { accent: "#e0a15e" , second: "#6cc4bb" , background: "#1c1712" , surface: "#262019" , overrides: { rowEven: "#322a20" } } },
    { id: "grape" , mode: "light" , accent: "#7048c8" , second: "#c0267e" , background: "#f5f2fc" , surface: "#ffffff" , overrides: { rowEven: "#f0ebfb" } ,
      dark: { accent: "#b197fc" , second: "#f783ac" , background: "#15111f" , surface: "#1e182c" , overrides: { rowEven: "#2a213d" } } },
    { id: "cerise" , mode: "dark" , accent: "#f06595" , second: "#ffa8d0" , background: "#1f0d16" , surface: "#2a1220" , overrides: { rowEven: "#3a1a2c" } ,
      light: { accent: "#b0164c" , second: "#e64980" , background: "#fdf2f6" , surface: "#ffffff" , overrides: { rowEven: "#fce8f0" } } },
    { id: "pink" , mode: "light" , accent: "#c2255c" , second: "#6b3fc0" , background: "#fdf0f5" , surface: "#ffffff" , overrides: { rowEven: "#fbe7ef" } ,
      dark: { accent: "#f783ac" , second: "#b197fc" , background: "#1f1018" , surface: "#2a1621" , overrides: { rowEven: "#3a2030" } } },
    // Wright State University: Green on Off White under a Green bar; switched
    // to dark, Gold on Black with Dark Green panels under a Gold bar.
    { id: "wsu" , mode: "light" , accent: ThemePalettes.wsu.green , second: ThemePalettes.wsu.gold , background: ThemePalettes.wsu.off_white , surface: "#ffffff" ,
      overrides: { bar: ThemePalettes.wsu.green , barText: "#ffffff" , rowEven: ThemePalettes.wsu.faded_gold } ,
      dark: { accent: ThemePalettes.wsu.gold , second: ThemePalettes.wsu.yellow , background: ThemePalettes.wsu.black , surface: ThemePalettes.wsu.dark_green ,
        overrides: { bar: ThemePalettes.wsu.gold , barText: ThemePalettes.wsu.black , rowEven: ThemePalettes.wsu.black } } },
    // The Ohio State University: Scarlet on Gray Light 90 with Gray Dark 40 for
    // where you are; switched to dark, Scarlet on Gray Dark 80 with Gray Dark 60 panels.
    // Text is the gray shades; dark links and outline buttons are gray tints,
    // never a scarlet tint (no scarlet reads on a dark card). The bar across
    // the top is Scarlet with White words in both modes.
    { id: "osu" , since: 1 , mode: "light" , accent: ThemePalettes.osu.scarlet , second: ThemePalettes.osu.gray_dark_40 , background: ThemePalettes.osu.gray_light_90 , surface: ThemePalettes.osu.white ,
      overrides: { text: ThemePalettes.osu.gray_dark_80 , bar: ThemePalettes.osu.scarlet , barText: ThemePalettes.osu.white , rowEven: ThemePalettes.osu.gray_light_80 } ,
      dark: { accent: ThemePalettes.osu.scarlet , second: ThemePalettes.osu.gray , background: ThemePalettes.osu.gray_dark_80 , surface: ThemePalettes.osu.gray_dark_60 ,
        overrides: { text: ThemePalettes.osu.gray_light_60 , link: ThemePalettes.osu.gray_light_40 , navLink: ThemePalettes.osu.gray_light_40 ,
          accentText: ThemePalettes.osu.gray_light_40 , bar: ThemePalettes.osu.scarlet , barText: ThemePalettes.osu.white , rowEven: ThemePalettes.osu.gray_dark_80 } } },
    { id: "midnight" , mode: "dark" , accent: "#8c7cff" , second: "#ffb86b" , background: "#0e1020" , surface: "#171a30" , overrides: { rowEven: "#22264a" } ,
      light: { accent: "#5b4bd6" , second: "#c26a00" , background: "#f3f3fb" , surface: "#ffffff" , overrides: { rowEven: "#eeedfa" } } },
    { id: "slate" , mode: "dark" , accent: "#4fb3a9" , second: "#e6b450" , background: "#15191e" , surface: "#1d232a" , overrides: { rowEven: "#262e37" } ,
      light: { accent: "#2b7a72" , second: "#a0711a" , background: "#f2f4f6" , surface: "#ffffff" , overrides: { rowEven: "#f0f3f5" } } },
  ],

  // Changes to a built-in theme after people may have saved it: a saved list
  // holds a copy, so editing builtIn alone never reaches them. Each change
  // names the theme (id), the mode, an override field, what it was (null:
  // not set) and what it is now (null: not set, so the worked-out color
  // shows). A saved theme gets it once, when its list has not seen that
  // since, and only while the field is still what it was: a color someone
  // set themselves stays. Give each new batch one more than the highest
  // since so far, here or in builtIn, and add the same values to builtIn.
  builtInChanges: [
    // The bar across the top in the brand's colors.
    { since: 2 , id: "osu" , mode: "light" , field: "bar" , was: null , now: ThemePalettes.osu.scarlet },
    { since: 2 , id: "osu" , mode: "light" , field: "barText" , was: null , now: ThemePalettes.osu.white },
    { since: 2 , id: "osu" , mode: "dark" , field: "bar" , was: null , now: ThemePalettes.osu.scarlet },
    { since: 2 , id: "osu" , mode: "dark" , field: "barText" , was: null , now: ThemePalettes.osu.white },
    { since: 2 , id: "wsu" , mode: "light" , field: "bar" , was: null , now: ThemePalettes.wsu.green },
    { since: 2 , id: "wsu" , mode: "light" , field: "barText" , was: null , now: "#ffffff" },
    { since: 2 , id: "wsu" , mode: "dark" , field: "bar" , was: null , now: ThemePalettes.wsu.gold },
    { since: 2 , id: "wsu" , mode: "dark" , field: "barText" , was: null , now: ThemePalettes.wsu.black },
    // Each theme's own color for every other table row.
    { since: 3 , id: "default" , mode: "light" , field: "rowEven" , was: null , now: "#edf2fb" },
    { since: 3 , id: "default" , mode: "dark" , field: "rowEven" , was: null , now: "#222b38" },
    { since: 3 , id: "ocean" , mode: "light" , field: "rowEven" , was: null , now: "#e6f2f5" },
    { since: 3 , id: "ocean" , mode: "dark" , field: "rowEven" , was: null , now: "#183540" },
    { since: 3 , id: "forest" , mode: "light" , field: "rowEven" , was: null , now: "#eaf3e7" },
    { since: 3 , id: "forest" , mode: "dark" , field: "rowEven" , was: null , now: "#1f3324" },
    { since: 3 , id: "sepia" , mode: "light" , field: "rowEven" , was: null , now: "#f2e8d6" },
    { since: 3 , id: "sepia" , mode: "dark" , field: "rowEven" , was: null , now: "#322a20" },
    { since: 3 , id: "grape" , mode: "light" , field: "rowEven" , was: null , now: "#f0ebfb" },
    { since: 3 , id: "grape" , mode: "dark" , field: "rowEven" , was: null , now: "#2a213d" },
    { since: 3 , id: "cerise" , mode: "light" , field: "rowEven" , was: null , now: "#fce8f0" },
    { since: 3 , id: "cerise" , mode: "dark" , field: "rowEven" , was: null , now: "#3a1a2c" },
    { since: 3 , id: "pink" , mode: "light" , field: "rowEven" , was: null , now: "#fbe7ef" },
    { since: 3 , id: "pink" , mode: "dark" , field: "rowEven" , was: null , now: "#3a2030" },
    { since: 3 , id: "wsu" , mode: "light" , field: "rowEven" , was: null , now: ThemePalettes.wsu.faded_gold },
    { since: 3 , id: "wsu" , mode: "dark" , field: "rowEven" , was: null , now: ThemePalettes.wsu.black },
    { since: 3 , id: "osu" , mode: "light" , field: "rowEven" , was: null , now: ThemePalettes.osu.gray_light_80 },
    { since: 3 , id: "osu" , mode: "dark" , field: "rowEven" , was: null , now: ThemePalettes.osu.gray_dark_80 },
    { since: 3 , id: "midnight" , mode: "light" , field: "rowEven" , was: null , now: "#eeedfa" },
    { since: 3 , id: "midnight" , mode: "dark" , field: "rowEven" , was: null , now: "#22264a" },
    { since: 3 , id: "slate" , mode: "light" , field: "rowEven" , was: null , now: "#f0f3f5" },
    { since: 3 , id: "slate" , mode: "dark" , field: "rowEven" , was: null , now: "#262e37" },
  ],

  // A saved theme with the built-in changes its list has not seen applied,
  // in place, in the mode it is in and the one it keeps for later.
  applyBuiltInChanges( theme , seen ) {
    this.builtInChanges.forEach( ( change ) => {
      if ( change.since <= seen || change.id !== theme.id ) return;
      const colors = theme.mode === change.mode ? theme : theme[ change.mode ];
      if ( !colors || typeof colors !== "object" ) return;
      const overrides = colors.overrides = Object.assign( {} , colors.overrides || {} );
      const current = overrides[ change.field ];
      const same = change.was === null ? current === undefined
        : String( current || "" ).toLowerCase() === change.was.toLowerCase();
      if ( !same ) return;
      if ( change.now === null ) delete overrides[ change.field ];
      else overrides[ change.field ] = change.now;
    } );
    return theme;
  },

  // What a theme leaves out.
  modes: {
    light: { background: "#f7f8fa" , surface: "#ffffff" , text: "#212529" },
    dark: { background: "#101215" , surface: "#191c21" , text: "#dee2e6" },
  },

  // Bootstrap's other button colors, each worked out per theme: a fill, the
  // label on it (Fg), and the outline version's label and border on a card
  // (Text). primary is the accent and has its own fields above.
  variants: [ "secondary" , "success" , "danger" , "warning" , "info" , "light" , "dark" ],
  // What success, danger and warning start from in each mode, before the
  // theme's accent is mixed in (buttonHarmony percent) so they belong to it.
  semantic: {
    light: { success: "#198754" , danger: "#dc3545" , warning: "#ffc107" },
    dark: { success: "#3fbf7f" , danger: "#ef6b75" , warning: "#ffcd39" },
  },
  buttonHarmony: 12,

  // A theme's button: shape, weight, depth and case. Missing or unknown
  // choices fall back to buttonDefault: rounded, normal weight, raised, as written.
  buttonDefault: { shape: "rounded" , weight: "normal" , depth: "raised" , case: "normal" },
  buttonChoices: {
    shape: { square: { "--app-btn-radius": "0" } , soft: { "--app-btn-radius": "0.375rem" } ,
      rounded: { "--app-btn-radius": "0.75rem" } , pill: { "--app-btn-radius": "50rem" } },
    weight: { normal: { "--app-btn-weight": "400" } , medium: { "--app-btn-weight": "500" } , bold: { "--app-btn-weight": "700" } },
    depth: {
      flat: { "--app-btn-shadow": "0 0 0 transparent" , "--app-btn-image": "none" },
      raised: { "--app-btn-shadow": "0 1px 2px rgba(0, 0, 0, 0.2), 0 3px 8px rgba(0, 0, 0, 0.14)" , "--app-btn-image": "none" },
      glossy: { "--app-btn-shadow": "inset 0 1px 0 rgba(255, 255, 255, 0.3), 0 1px 3px rgba(0, 0, 0, 0.25)" ,
        "--app-btn-image": "linear-gradient(180deg, rgba(255, 255, 255, 0.24), rgba(255, 255, 255, 0) 55%, rgba(0, 0, 0, 0.08))" },
    },
    case: { normal: { "--app-btn-transform": "none" , "--app-btn-spacing": "normal" } ,
      upper: { "--app-btn-transform": "uppercase" , "--app-btn-spacing": "0.06em" } },
  },

  // How much of the second color goes into each layer, in percent, so a nested
  // card stands off its card and the card off the page.
  tints: { page: 3.5 , surface: 1.75 , nested: 8.75 , chrome: 10 , info: 14 , infoBorder: 45 , row: 8 },

  // Field of colors() -> custom property in style.css, which hands them on to
  // Bootstrap. Every one of them can be overridden.
  vars: {
    text: "--app-text",
    accent: "--app-accent",
    accentFg: "--app-accent-fg",
    accentText: "--app-accent-text",
    second: "--app-second",
    secondFg: "--app-second-fg",
    secondText: "--app-second-text",
    link: "--app-link",
    navLink: "--app-nav-link",
    background: "--app-bg",
    surface: "--app-surface",
    nested: "--app-nested",
    chrome: "--app-chrome",
    bar: "--app-bar",
    barText: "--app-bar-text",
    rowOdd: "--app-row-odd",
    rowEven: "--app-row-even",
    info: "--app-info",
    infoBorder: "--app-info-border",
    border: "--app-border",
  },

  // Pairs that must stay readable: [ front , back ] fields of colors(). check()
  // and scripts/check_themes.js both use them. Names are language.yaml keys
  // (theme.check_<name>).
  pairs: {
    text_card: [ "text" , "surface" ],
    text_nested: [ "text" , "nested" ],
    text_info: [ "text" , "info" ],
    link: [ "link" , "nested" ],
    button: [ "accentFg" , "accent" ],
    outline_primary: [ "accentText" , "surface" ],
    heading: [ "secondText" , "nested" ],
    active_nav: [ "secondFg" , "second" ],
    sidebar_link: [ "navLink" , "chrome" ],
    top_bar: [ "barText" , "bar" ],
    row_odd: [ "text" , "rowOdd" ],
    row_even: [ "text" , "rowEven" ],
    link_row: [ "link" , "rowEven" ],
  },

  // The themes on offer, and the one in use (its id).
  list: [],
  // Whether list is the person's own rather than the defaults.
  custom: false,
  current: "default",
  // WCAG AA for text.
  minContrast: 4.5,

  // A built-in theme with its name filled in, ready to be saved in a list.
  named( theme ) {
    const copy = this.copy( theme );
    delete copy.since;
    if ( !copy.name ) copy.name = ( typeof I18n === "undefined" ? "" : I18n.get( "theme.preset_" + theme.id ) ) || theme.id;
    return copy;
  },

  copy( theme ) {
    const copy = Object.assign( {} , theme );
    copy.overrides = Object.assign( {} , theme.overrides || {} );
    if ( theme.button ) copy.button = Object.assign( {} , theme.button );
    Object.keys( this.modes ).forEach( ( mode ) => {
      if ( theme[ mode ] ) copy[ mode ] = Object.assign( {} , theme[ mode ] , { overrides: Object.assign( {} , theme[ mode ].overrides || {} ) } );
    } );
    return copy;
  },

  // The fields that belong to one mode. The name and the button style are the
  // theme's whatever the mode.
  modeFields: [ "accent" , "second" , "background" , "surface" , "overrides" ],

  // Switches a theme to light or dark, in place. Its colors for the mode it
  // leaves are kept under that mode's name, and any it has for the mode it
  // goes to come back, so WSU switched to dark is WSU's dark colors and
  // switched back is its light ones again. A theme with nothing kept for the
  // new mode keeps its colors, as before.
  setMode( theme , mode ) {
    if ( theme.mode === mode || !( mode in this.modes ) ) return theme;
    const leaving = {};
    this.modeFields.forEach( ( field ) => { if ( theme[ field ] !== undefined ) leaving[ field ] = theme[ field ]; } );
    const coming = theme[ mode ];
    if ( coming ) {
      this.modeFields.forEach( ( field ) => {
        if ( coming[ field ] !== undefined ) theme[ field ] = coming[ field ];
        else delete theme[ field ];
      } );
      theme.overrides = Object.assign( {} , theme.overrides || {} );
    }
    delete theme[ mode ];
    theme[ theme.mode ] = leaving;
    theme.mode = mode;
    return theme;
  },

  find( id ) {
    return this.list.find( function ( theme ) { return theme.id === id; } ) || this.list[ 0 ] || this.builtIn[ 0 ];
  },

  // What was kept in this browser: a whole theme, or (from before themes could
  // be edited) a built-in one's id.
  restore() {
    let saved = null;
    try {
      const raw = window.localStorage.getItem( this.storageKey ) || "";
      if ( raw.charAt( 0 ) === "{" ) saved = JSON.parse( raw );
      // An id, or from before Light and Dark were one theme, "light" or "dark":
      // Default in that mode.
      else if ( raw in this.modes ) saved = this.setMode( this.copy( this.builtIn[ 0 ] ) , raw );
      else if ( raw !== "" ) saved = this.builtIn.find( function ( theme ) { return theme.id === raw; } ) || null;
    } catch ( error ) {
      // Storage blocked (private window, previews) or unreadable: stay light.
    }
    if ( !this.valid( saved ) ) saved = this.builtIn[ 0 ];
    else this.applyBuiltInChanges( saved , this.keptSeen() );
    this.list = this.builtIn.slice();
    this.current = saved.id;
    this.apply( saved );
  },

  // Enough of a theme to paint, so a broken stored value never breaks the page.
  valid( theme ) {
    const hex = /^#[0-9a-f]{6}$/i;
    return Boolean( theme && typeof theme === "object" && ( theme.mode === "light" || theme.mode === "dark" )
      && hex.test( theme.accent || "" ) && hex.test( theme.second || "" ) );
  },

  // Keeps the theme in use for the next first paint. Plain Default in light is
  // kept as nothing at all, which is what a new browser starts with anyway.
  keep( theme ) {
    try {
      let plain = theme.id === this.builtIn[ 0 ].id && theme.mode === "light"
        && JSON.stringify( this.colors( theme ) ) === JSON.stringify( this.colors( this.builtIn[ 0 ] ) );
      if ( plain && JSON.stringify( this.buttonStyle( theme ) ) !== JSON.stringify( this.buttonStyle( this.builtIn[ 0 ] ) ) ) plain = false;
      if ( plain ) window.localStorage.removeItem( this.storageKey );
      else window.localStorage.setItem( this.storageKey , JSON.stringify( theme ) );
      window.localStorage.setItem( this.storageKey + ".builtins" , String( this.builtInsSeen() ) );
    } catch ( error ) {
      // Not remembered for next time, but still applied now.
    }
  },

  // Which built-in changes the theme kept in this browser has seen.
  keptSeen() {
    try {
      return Number( window.localStorage.getItem( this.storageKey + ".builtins" ) ) || 0;
    } catch ( error ) {
      return 0;
    }
  },

  apply( theme ) {
    const root = document.documentElement;
    if ( theme.mode === "dark" ) root.setAttribute( "data-bs-theme" , "dark" );
    else root.removeAttribute( "data-bs-theme" );
    const colors = this.colors( theme );
    Object.keys( this.vars ).forEach( ( field ) => root.style.setProperty( this.vars[ field ] , colors[ field ] ) );
    // The quieter words on the bar (the tagline).
    root.style.setProperty( "--app-bar-muted" , this.muted( colors.barText , colors.bar ) );
    const style = this.buttonStyle( theme );
    Object.keys( style ).forEach( ( name ) => root.style.setProperty( name , style[ name ] ) );
  },

  // A theme's button choices, each known one or the default.
  button( theme ) {
    const chosen = ( theme && theme.button ) || {};
    const result = {};
    Object.keys( this.buttonDefault ).forEach( ( key ) => {
      result[ key ] = chosen[ key ] in this.buttonChoices[ key ] ? chosen[ key ] : this.buttonDefault[ key ];
    } );
    return result;
  },

  // The custom properties style.css reads for every button's shape.
  buttonStyle( theme ) {
    const button = this.button( theme );
    return Object.assign( {} , ...Object.keys( button ).map( ( key ) => this.buttonChoices[ key ][ button[ key ] ] ) );
  },

  changed() {
    this.onChange.forEach( ( listener ) => listener() );
  },

  // The account's themes, from /api/me (or a save's reply). A person who never
  // picked one on their account keeps what this browser had, if it is on offer.
  load( me ) {
    const kept = this.current;
    this.custom = Boolean( me.themes_custom );
    this.list = Array.isArray( me.themes ) && me.themes.length > 0
      ? this.withNewBuiltIns( me.themes.map( ( theme ) => this.copy( theme ) ) , me.themes_builtins || 0 )
      : this.builtIn.map( ( theme ) => this.named( theme ) );
    this.current = this.find( me.theme_id || kept ).id;
    this.show();
  },

  // Paints the theme in use and keeps it for next time.
  show() {
    const theme = this.find( this.current );
    this.apply( theme );
    this.keep( theme );
    this.changed();
  },

  // Picking is undoable, and quick picks merge into one step.
  pick( id ) {
    const previous = this.current;
    if ( previous === id ) return Promise.resolve();
    const choose = async ( chosen ) => {
      this.current = this.find( chosen ).id;
      this.show();
      await Api.setTheme( this.current );
    };
    return Undo.run( {
      label: I18n.get( "undo.theme" ),
      merge: "theme",
      screen: null,
      do: () => choose( id ),
      undo: () => choose( previous ),
    } );
  },

  // Saves someone's whole list (null: back to the defaults) and which one they
  // use, and takes the server's answer as the new state.
  async store( list , id ) {
    const reply = await Api.setThemes( list , id , this.builtInsSeen() );
    this.load( reply );
  },

  // Which built-in themes a list saved now has seen: the highest since.
  builtInsSeen() {
    return Math.max( 0 , ...this.builtIn.map( ( theme ) => theme.since || 0 ) ,
      ...this.builtInChanges.map( ( change ) => change.since ) );
  },

  // A saved list with the built-in changes newer than seen made to its
  // themes, and every built-in theme newer than seen added, each just after
  // the built-in before it (or at the end), while there is room (40, the
  // server's limit). One already there by id is left as it is.
  withNewBuiltIns( list , seen ) {
    const result = list.map( ( theme ) => this.applyBuiltInChanges( theme , seen ) );
    this.builtIn.forEach( ( theme , index ) => {
      if ( ( theme.since || 0 ) <= seen || result.length >= 40 ) return;
      if ( result.some( ( item ) => item.id === theme.id ) ) return;
      let at = result.length;
      for ( let back = index - 1; back >= 0; back -= 1 ) {
        const found = result.findIndex( ( item ) => item.id === this.builtIn[ back ].id );
        if ( found >= 0 ) {
          at = found + 1;
          break;
        }
      }
      result.splice( at , 0 , this.named( theme ) );
    } );
    return result;
  },

  // Every color the page needs, from a theme's few, before its overrides.
  // Fills keep the color as chosen. Anything read as text is pushed until it
  // is readable, on the nested card, the most tinted place it can land: WSU's
  // gold is gold on a progress bar and darker in a heading.
  derived( theme ) {
    const mode = this.modes[ theme.mode ] || this.modes.light;
    const background = theme.background || mode.background;
    const surface = theme.surface || mode.surface;
    const second = theme.second;
    const card = this.mix( second , surface , this.tints.surface );
    const nested = this.mix( second , surface , this.tints.nested );
    const chrome = this.mix( second , surface , this.tints.chrome );
    const result = {
      text: mode.text,
      accent: theme.accent,
      accentFg: this.readableOn( theme.accent ),
      // The outline button's label and border, read on the card.
      accentText: this.asText( theme.accent , card ),
      second: second,
      secondFg: this.readableOn( second ),
      secondText: this.asText( second , nested ),
      link: this.asText( theme.accent , nested ),
      navLink: this.asText( theme.accent , chrome ),
      background: this.mix( second , background , this.tints.page ),
      surface: card,
      nested: nested,
      chrome: chrome,
      // The bar across the top: the sidebar's ground and the page's words,
      // until a theme gives it colors of its own (colors() keeps them
      // following chrome and text).
      bar: chrome,
      barText: mode.text,
      // Table rows alternate: the card, then the card tinted with the second
      // color. Each built-in theme sets its own (rowEven in its overrides);
      // colors() keeps these following an edited card.
      rowOdd: card,
      rowEven: this.mix( second , card , this.tints.row ),
      info: this.mix( second , card , this.tints.info ),
      infoBorder: this.mix( second , card , this.tints.infoBorder ),
      // From the card, not the page: most borders sit on a card, and a card can be
      // a long way from its page (WSU's dark green panels on black).
      border: this.mix( mode.text , card , 20 ),
    };
    // The other buttons. A fill stays close to its color but is moved until
    // black or white reads on it; an outline's label is read on the card.
    const semantic = this.semantic[ theme.mode ] || this.semantic.light;
    const fills = {
      secondary: this.mix( second , this.mix( mode.text , card , 58 ) , 15 ),
      success: this.mix( theme.accent , semantic.success , this.buttonHarmony ),
      danger: this.mix( theme.accent , semantic.danger , this.buttonHarmony ),
      warning: this.mix( theme.accent , semantic.warning , this.buttonHarmony ),
      info: second,
      light: this.mix( second , "#f8f9fa" , 10 ),
      dark: this.mix( second , "#212529" , 12 ),
    };
    this.variants.forEach( ( variant ) => {
      const name = this.buttonField( variant );
      const fill = this.asFill( fills[ variant ] );
      result[ name ] = fill;
      result[ name + "Fg" ] = this.readableOn( fill );
      result[ name + "Text" ] = this.asText( fill , card );
    } );
    return result;
  },

  // "danger" -> "btnDanger", the field of colors() for that button's fill.
  buttonField( variant ) {
    return "btn" + variant.charAt( 0 ).toUpperCase() + variant.slice( 1 );
  },

  // This color, moved darker (or lighter) until black or white reads on it.
  asFill( color ) {
    const label = this.readableOn( color );
    const away = label === "#ffffff" ? "#000000" : "#ffffff";
    for ( let step = 0 ; step <= 100 ; step += 2 ) {
      const tried = this.mix( away , color , step );
      if ( this.contrast( tried , label ) >= this.minContrast ) return tried;
    }
    return away;
  },

  // What the page uses: the worked-out colors, with the theme's overrides on top.
  colors( theme ) {
    const colors = this.derived( theme );
    const overrides = theme.overrides || {};
    Object.keys( overrides ).forEach( ( field ) => {
      if ( field in colors ) colors[ field ] = overrides[ field ];
    } );
    // The bar follows an edited sidebar ground and text, unless it has
    // colors of its own.
    if ( !overrides.bar ) colors.bar = colors.chrome;
    if ( !overrides.barText ) colors.barText = colors.text;
    // Table rows follow an edited card and second color the same way.
    if ( !overrides.rowOdd ) colors.rowOdd = colors.surface;
    if ( !overrides.rowEven ) colors.rowEven = this.mix( colors.second , colors.surface , this.tints.row );
    return colors;
  },

  // The pairs that are too hard to read in this theme, worst first:
  // [ { name , front , back , ratio } ]. Only an override can cause one; the
  // built-in themes are held to none by scripts/check_themes.js.
  check( theme ) {
    const colors = this.colors( theme );
    return Object.keys( this.pairs ).map( ( name ) => {
      const [ front , back ] = this.pairs[ name ];
      return { name: name , front: front , back: back , ratio: this.contrast( colors[ front ] , colors[ back ] ) };
    } ).filter( ( pair ) => pair.ratio < this.minContrast ).sort( ( a , b ) => a.ratio - b.ratio );
  },

  // percent of over, the rest under.
  mix( over , under , percent ) {
    const channel = function ( color , offset ) { return parseInt( color.slice( offset , offset + 2 ) , 16 ); };
    return "#" + [ 1 , 3 , 5 ].map( function ( offset ) {
      const mixed = channel( over , offset ) * percent / 100 + channel( under , offset ) * ( 100 - percent ) / 100;
      return Math.round( mixed ).toString( 16 ).padStart( 2 , "0" );
    } ).join( "" );
  },

  // Black or white, for a label on this color.
  readableOn( color ) {
    return this.contrast( color , "#ffffff" ) >= this.contrast( color , "#0b0d10" ) ? "#ffffff" : "#0b0d10";
  },

  // This color, moved toward black or white until text in it reads on ground.
  asText( color , ground ) {
    const away = this.luminance( ground ) > 0.4 ? "#000000" : "#ffffff";
    for ( let step = 0 ; step <= 100 ; step += 2 ) {
      const tried = this.mix( away , color , step );
      if ( this.contrast( tried , ground ) >= this.minContrast ) return tried;
    }
    return away;
  },

  // A quieter line of text in this color, still readable on ground: mixed
  // into the ground as far as it can go and still read. It moves toward the
  // text itself, never away from it: on a mid-tone ground pushing toward
  // white would turn dark words white.
  muted( text , ground ) {
    for ( let percent = 62 ; percent < 100 ; percent += 2 ) {
      const tried = this.mix( text , ground , percent );
      if ( this.contrast( tried , ground ) >= this.minContrast ) return tried;
    }
    return text;
  },

  // Relative luminance (WCAG) of #rrggbb.
  luminance( hex ) {
    const channel = function ( offset ) {
      const value = parseInt( hex.slice( offset , offset + 2 ) , 16 ) / 255;
      return value <= 0.03928 ? value / 12.92 : Math.pow( ( value + 0.055 ) / 1.055 , 2.4 );
    };
    return 0.2126 * channel( 1 ) + 0.7152 * channel( 3 ) + 0.0722 * channel( 5 );
  },

  contrast( first , second ) {
    const a = this.luminance( first ) , b = this.luminance( second );
    return ( Math.max( a , b ) + 0.05 ) / ( Math.min( a , b ) + 0.05 );
  },
};

// Every button variant's three colors are custom properties, and pairs that
// must read: its label on its fill, and the outline's label on a card.
Theme.variants.forEach( ( variant ) => {
  const name = Theme.buttonField( variant );
  Theme.vars[ name ] = "--app-btn-" + variant;
  Theme.vars[ name + "Fg" ] = "--app-btn-" + variant + "-fg";
  Theme.vars[ name + "Text" ] = "--app-btn-" + variant + "-text";
  Theme.pairs[ "button_" + variant ] = [ name + "Fg" , name ];
  Theme.pairs[ "outline_" + variant ] = [ name + "Text" , "surface" ];
} );

Theme.restore();
