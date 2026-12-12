// The Playlists screen: pick which tracks from the archive go in (a show, an
// order, how many, how good a match), see what that would hold, download it as
// a file, or create it in a streaming account. app.js calls Playlists.init( me )
// for everyone signed in; creating needs a role that may write.
//
// The preview, the downloads and the Create buttons all follow the same
// choices, so changing one redraws the lot: the preview is asked from the
// server (GET /api/history/playlist) and the download links are rebuilt from
// the same fields.
//
// Creating a playlist happens in someone else's service, so it cannot be
// undone from here and has no Undo: the result says where it is.
const Playlists = {
  order: [ "apple" , "spotify" , "youtube" ],
  // Typing in a number field waits for a pause, like a search box.
  typingMs: 400,
  limitMax: 1000,
  setsKeys: false,
  defaultLimit: 100,
  showsSignature: "",
  createSignature: "",
  token: 0,
  loadedOnce: false,

  init( me ) {
    // Who may set the keys on the Streaming services screen (streaming.js):
    // nobody looking through a view link, and no viewer.
    this.setsKeys = ( Boolean( me.is_owner ) || me.account_role === "instance_admin" ) && me.role !== "viewer" && !me.viewing;
    [ "playlists-show" , "playlists-order" , "playlists-service" ].forEach( ( id ) => {
      Dom.get( id ).addEventListener( "change" , () => this.refresh() );
    } );
    [ "playlists-limit" , "playlists-score" ].forEach( ( id ) => {
      Dom.typed( Dom.get( id ) , () => this.refresh() , this.typingMs );
    } );
    Dom.get( "playlists-form" ).addEventListener( "submit" , ( event ) => event.preventDefault() );
    // Read when the screen is opened, not at start-up: what is matched grows
    // while the app runs.
    window.addEventListener( "nav" , () => {
      if ( Nav.current() === "playlists" ) this.open();
    } );
  },

  async open() {
    try {
      const status = await Api.historyStatus();
      this.defaultLimit = status.playlistLimit || this.defaultLimit;
      this.drawShows( status.shows );
      const limit = Dom.get( "playlists-limit" );
      if ( limit.value === "" && !this.loadedOnce ) limit.value = String( this.defaultLimit );
    } catch ( error ) {
      App.showError( error.message );
      return;
    }
    this.loadedOnce = true;
    await this.refresh();
  },

  // The show menu: "All shows" and each show, keeping the one picked.
  drawShows( shows ) {
    const signature = JSON.stringify( shows.map( ( show ) => show.name ) );
    if ( signature === this.showsSignature ) return;
    this.showsSignature = signature;
    const select = Dom.get( "playlists-show" );
    const picked = select.value;
    Dom.swap( select , Dom.el( "option" , { text: I18n.get( "playlists.show_all" ) , attrs: { value: "" } } ) ,
      ...shows.map( ( show ) => Dom.el( "option" , { text: show.name , attrs: { value: show.name } } ) ) );
    select.value = shows.some( ( show ) => show.name === picked ) ? picked : "";
  },

  // The choices as the API's fields. A number that is not in range is left
  // out, so the server's own default applies rather than a refusal.
  choices() {
    const limit = Number.parseInt( Dom.get( "playlists-limit" ).value , 10 );
    const score = Number.parseFloat( Dom.get( "playlists-score" ).value );
    return {
      show: Dom.get( "playlists-show" ).value,
      order: Dom.get( "playlists-order" ).value,
      service: Dom.get( "playlists-service" ).value,
      limit: limit >= 1 && limit <= this.limitMax ? limit : undefined,
      minScore: score >= 0 && score <= 1 ? score : undefined,
    };
  },

  num( value ) {
    return ( value || 0 ).toLocaleString( "en-US" );
  },

  async refresh() {
    const token = ++this.token;
    const choices = this.choices();
    this.drawDownloads( choices );
    let data;
    try {
      data = await Api.historyPlaylist( choices );
    } catch ( error ) {
      if ( token !== this.token ) return;
      Dom.text( Dom.get( "playlists-summary" ) , I18n.get( "playlists.preview_failed" ) );
      App.showError( error.message );
      return;
    }
    if ( token !== this.token ) return;

    Dom.text( Dom.get( "playlists-summary" ) , I18n.fill( "playlists.preview_summary" , {
      tracks: this.num( data.tracks ) , playable: this.num( data.playable ) , unresolved: this.num( data.unresolved ) ,
    } ) );
    const table = Dom.get( "playlists-table" );
    Dom.swap( table.querySelector( "tbody" ) , ...data.items.map( ( entry ) => Dom.el( "tr" , { children: [
      Dom.el( "td" , { text: I18n.get( "services." + entry.service ) || entry.service } ),
      Dom.el( "td" , { text: entry.title || "" } ),
      Dom.el( "td" , { text: entry.artist || "" } ),
      Dom.el( "td" , { text: this.num( entry.playCount ) } ),
      Dom.el( "td" , { text: entry.score == null ? "" : entry.score.toFixed( 2 ) } ),
    ] } ) ) );
    if ( data.items.length === 0 ) Pager.empty( table );
    Pager.label( "playlists-table" );

    // YouTube builds a temporary playlist from the ids in the address, with no
    // account: offered only when some videos are matched.
    const youtube = Dom.get( "playlists-dl-youtube" );
    const ok = Boolean( data.youtubeInstantUrl ) && /^https:\/\//i.test( data.youtubeInstantUrl );
    if ( ok ) youtube.setAttribute( "href" , data.youtubeInstantUrl );
    Dom.show( youtube , ok );
    Dom.show( Dom.get( "playlists-youtube-none" ) , !ok );

    this.drawCreate( data.services );
  },

  // The file links carry the same choices as the preview.
  drawDownloads( choices ) {
    Dom.get( "playlists-dl-m3u" ).setAttribute( "href" , Api.historyExportPath( "playlist.m3u8" , choices ) );
    Dom.get( "playlists-dl-csv" ).setAttribute( "href" , Api.historyExportPath( "playlist.csv" , choices ) );
  },

  // What is still missing, in plain words.
  fieldNames( fields ) {
    return ( fields || [] ).map( ( name ) => I18n.get( "playlists.field_" + name ) || name ).join( ", " );
  },

  // One button per service, enabled only where it can create; otherwise it says
  // what is missing. Redrawn only when that changes, so a press in progress is
  // not replaced under the person pressing it.
  drawCreate( services ) {
    const signature = JSON.stringify( this.order.map( ( key ) => {
      const state = services[ key ] || {};
      return [ key , state.canCreate , state.missingForCreate ];
    } ) );
    if ( signature === this.createSignature ) return;
    this.createSignature = signature;
    Dom.swap( Dom.get( "playlists-create" ) , ...this.order.filter( ( key ) => services[ key ] ).map( ( key ) => {
      const state = services[ key ];
      const service = I18n.get( "services." + key );
      const button = Dom.el( "button" , {
        class: "btn btn-primary d-inline-flex align-items-center justify-content-center gap-2",
        attrs: { type: "button" , "data-key": "playlists-create-" + key , ...( state.canCreate ? {} : { disabled: "disabled" } ) },
        children: [
          Dom.el( "i" , { class: "bi bi-plus-circle" , attrs: { "aria-hidden": "true" } } ),
          Dom.el( "span" , { text: I18n.fill( "playlists.create_button" , { service: service } ) } ),
        ],
        on: { click: () => this.create( key ) },
      } );
      const note = Dom.el( "p" , { class: "form-text mb-0" } );
      if ( state.canCreate ) {
        note.textContent = I18n.get( "playlists.ready" );
      } else {
        note.textContent = I18n.fill( this.setsKeys ? "playlists.needs" : "playlists.needs_other" , { fields: this.fieldNames( state.missingForCreate ) } );
        if ( this.setsKeys ) {
          note.append( " " , Dom.el( "a" , { text: I18n.get( "playlists.needs_link" ) , attrs: { href: "/admin/streaming" } } ) );
        }
      }
      return Dom.el( "div" , { class: "col" , children: [
        Dom.el( "div" , { class: "d-flex flex-column align-items-start gap-2" , children: [ button , note ] } ),
      ] } );
    } ) );
  },

  // Creates the playlist in the chosen service from the choices on screen.
  async create( service ) {
    const result = Dom.get( "playlists-result" );
    const problem = Dom.get( "playlists-problem" );
    Dom.show( result , false );
    Dom.show( problem , false );
    const label = I18n.get( "services." + service );
    let made;
    try {
      made = await Api.createPlaylist( {
        ...this.choices() ,
        service: service ,
        name: Dom.get( "playlists-name" ).value.trim() ,
        public: Dom.get( "playlists-public" ).checked ,
      } );
    } catch ( error ) {
      // A 409 says the service is not set up, or refused; either way the
      // reason goes here, beside the buttons, not in the page banner.
      const missing = error.payload && error.payload.missing;
      Dom.text( problem , missing && missing.length
        ? I18n.fill( "playlists.needs" , { fields: this.fieldNames( missing ) } )
        : I18n.fill( "playlists.create_failed" , { service: label , error: error.message } ) );
      Dom.show( problem , true );
      Dom.reveal( problem );
      return;
    }
    const text = I18n.fill( "playlists.created" , { service: label , added: this.num( made.added ) , skipped: this.num( made.skipped ) } );
    const url = made.url && /^https?:\/\//i.test( made.url ) ? made.url : "";
    const nodes = [ Dom.el( "span" , { text: text } ) ];
    if ( url ) {
      nodes.push( document.createTextNode( " " ) , Dom.el( "a" , {
        class: "alert-link",
        text: I18n.get( "playlists.created_open" ),
        attrs: { href: url , target: "_blank" , rel: "noopener noreferrer" },
      } ) );
    }
    Dom.swap( result , ...nodes );
    Dom.show( result , true );
    Dom.reveal( result );
    // A toast too, with a button to the playlist; nothing to undo.
    Dom.toast( text , "ok" , url ? {
      text: I18n.get( "playlists.created_open" ),
      run: () => window.open( url , "_blank" , "noopener,noreferrer" ),
    } : undefined );
  },
};
