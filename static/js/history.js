// The History screen: the most recent play, the archive's totals, and every
// play, day by day, with Apple Music / Spotify / YouTube buttons on each.
// app.js calls PlayHistory.init( me ) for everyone signed in.
//
// A port of the old page's app.js. What changed with the shell:
//   - rows are built with Dom.el (never HTML strings), and every word is in
//     language.yaml;
//   - new plays arrive over the server's event stream (/api/history/events)
//     instead of a 15 second poll. The stream only says "look again": the
//     plays themselves come through the same read as before (after=<newest>),
//     and a slow timer asks again in case the stream drops;
//   - nothing moves under the reader: a page of rows is built and then swapped
//     in, "Load more" adds below what is there, and new plays are held back as
//     "N new plays" while the reader is scrolled down.
//
// Times are US Eastern whatever the device's zone.
const PlayHistory = {
  zone: "America/New_York",
  pageSize: 60,
  // How often to ask again while the History screen is showing, in case the
  // event stream has dropped.
  fallbackMs: 60000,
  // Closer to the top than this (in pixels) and new plays go straight in.
  topZone: 200,
  // Apple Music catalogues differ by country.
  country: "us",
  // Button order, left to right. Drop a key to hide that service.
  order: [ "apple" , "spotify" , "youtube" ],
  icons: { apple: "bi-apple" , spotify: "bi-spotify" , youtube: "bi-youtube" },

  sort: "recent",       // "recent" (one row per play) or "plays" (one per track)
  q: "",
  show: "",
  items: [],
  total: 0,
  hasMore: false,
  loading: false,
  token: 0,
  pending: [],          // new plays held back while the reader is scrolled down
  newIds: new Set(),    // ids to mark on the next draw
  stale: false,         // counts have moved under a sort that cannot splice
  lastDay: null,        // the day heading last drawn, for appending
  lastStatusPlayed: null,
  nowPlaying: null,
  now: { id: null },    // what the now-playing card holds, so it is patched not rebuilt
  playlistLimit: 100,
  showsSignature: "",
  showBadges: new Map(),
  polling: false,
  pollAgain: false,
  source: null,
  ready: false,

  async init( me ) {
    const fmt = ( options ) => new Intl.DateTimeFormat( "en-US" , { timeZone: this.zone , ...options } );
    this.fmtClock = fmt( { hour: "numeric" , minute: "2-digit" } );
    this.fmtDay = fmt( { weekday: "long" , month: "long" , day: "numeric" } );
    this.fmtDayYear = fmt( { weekday: "long" , month: "long" , day: "numeric" , year: "numeric" } );
    this.fmtDateShort = fmt( { month: "short" , day: "numeric" , year: "numeric" } );
    this.fmtDate = fmt( { month: "short" , day: "numeric" } );
    this.fmtZone = fmt( { timeZoneName: "short" } );
    this.fmtKey = new Intl.DateTimeFormat( "en-CA" , { timeZone: this.zone , year: "numeric" , month: "2-digit" , day: "2-digit" } );

    this.list = Dom.get( "history-list" );
    this.listen();
    this.updateExportLinks();

    // Listening starts before the first look finishes: Nav.init may announce
    // the screen while the first page is still loading, and that must not be
    // missed. Nothing is polled until ready.
    window.addEventListener( "nav" , () => this.followScreen() );
    window.addEventListener( "linkstyle" , () => {
      // Every link is now written the other way. The now-playing card only
      // rebuilds when the song changes, so it is told to.
      this.now.id = null;
      this.redraw();
    } );
    document.addEventListener( "visibilitychange" , () => {
      if ( document.hidden || !this.onScreen() ) return;
      if ( this.stale ) this.load( true );
      this.poll();
    } );
    // Catch up on held-back updates once the reader scrolls back to the top.
    window.addEventListener( "scroll" , () => {
      if ( window.scrollY >= this.topZone || !this.onScreen() ) return;
      if ( this.pending.length ) this.flushPending();
      if ( this.stale ) this.load( true );
    } , { passive: true } );
    // Keeps "3m ago" and the on-air progress bar honest between plays.
    window.setInterval( () => this.tick() , 1000 );
    window.setInterval( () => this.poll() , this.fallbackMs );

    // The first look: totals, the newest play, and the first page, side by side.
    await Promise.allSettled( [ this.loadStatus() , this.loadNowPlaying() , this.load( true ) ] );
    this.ready = true;
    this.followScreen();
  },

  onScreen() {
    return Nav.current() === "history";
  },

  // The wiring of every control on the screen.
  listen() {
    Dom.all( 'input[name="history-sort"]' ).forEach( ( input ) => {
      input.addEventListener( "change" , () => {
        if ( !input.checked || input.value === this.sort ) return;
        this.sort = input.value;
        this.load( true );
      } );
    } );

    const search = Dom.get( "history-search" );
    const clear = Dom.get( "history-search-clear" );
    Dom.get( "history-search-form" ).addEventListener( "submit" , ( event ) => event.preventDefault() );
    search.addEventListener( "input" , () => Dom.show( clear , search.value !== "" ) );
    Dom.typed( search , () => {
      this.q = search.value.trim();
      this.updateExportLinks();
      this.load( true );
    } , 250 );
    clear.addEventListener( "click" , () => {
      search.value = "";
      Dom.show( clear , false );
      this.q = "";
      this.updateExportLinks();
      this.load( true );
      search.focus( { preventScroll: true } );
    } );

    Dom.get( "history-shows" ).addEventListener( "change" , ( event ) => {
      if ( !event.target.checked ) return;
      this.show = event.target.value;
      this.updateExportLinks();
      this.load( true );
    } );

    Dom.onPress( Dom.get( "history-empty-reset" ) , () => {
      search.value = "";
      Dom.show( clear , false );
      this.q = "";
      this.show = "";
      this.markShow();
      this.updateExportLinks();
      return this.load( true );
    } );

    Dom.onPress( Dom.get( "history-load-more" ) , () => this.load( false ) );
    // Pull the next page as the button scrolls into view.
    if ( "IntersectionObserver" in window ) {
      new IntersectionObserver( ( entries ) => {
        if ( entries[ 0 ].isIntersecting && this.hasMore && !this.loading ) this.load( false );
      } , { rootMargin: "300px" } ).observe( Dom.get( "history-load-more" ) );
    }

    // The playlist file's note and the YouTube link are worked out from what
    // is matched, which costs a request: only when the menu is opened.
    Dom.get( "history-export" ).addEventListener( "show.bs.dropdown" , () => this.refreshPlaylistState() );
  },

  // ---------- Eastern Time ----------

  zoneAbbr( date ) {
    const part = this.fmtZone.formatToParts( date || new Date() ).find( ( each ) => each.type === "timeZoneName" );
    return part ? part.value : "ET";
  },

  dayLabel( key ) {
    const today = this.fmtKey.format( new Date() );
    if ( key === today ) return I18n.get( "history.day_today" );
    if ( key === this.fmtKey.format( new Date( Date.now() - 86400000 ) ) ) return I18n.get( "history.day_yesterday" );
    // Noon, so re-reading the date can never land on the day before.
    const date = new Date( key + "T12:00:00Z" );
    return ( key.slice( 0 , 4 ) === today.slice( 0 , 4 ) ? this.fmtDay : this.fmtDayYear ).format( date );
  },

  relTime( iso ) {
    const seconds = ( Date.now() - new Date( iso ).getTime() ) / 1000;
    if ( seconds < 45 ) return I18n.get( "history.rel_now" );
    if ( seconds < 3600 ) return I18n.fill( "history.rel_minutes" , { n: Math.round( seconds / 60 ) } );
    if ( seconds < 86400 ) return I18n.fill( "history.rel_hours" , { n: Math.round( seconds / 3600 ) } );
    const days = Math.round( seconds / 86400 );
    return days === 1 ? I18n.get( "history.rel_day" ) : I18n.fill( "history.rel_days" , { n: days } );
  },

  num( value ) {
    return ( value || 0 ).toLocaleString( "en-US" );
  },

  // ---------- links to the streaming services ----------
  // The feed gives text, never a service id, so a track that is not matched
  // can only get a search URL built from what is already on the row. A matched
  // track carries { id, url, uri, score } per service and gets a link straight
  // to the song; the Streaming links card on Account picks which form.

  serviceLink( item , key ) {
    const hit = item.services && item.services[ key ];
    if ( !hit || !hit.id ) return null;
    const link = LinkStyle.get() === "url" ? ( hit.url || hit.uri ) : ( hit.uri || hit.url );
    // Only addresses a service would hand out: never a script.
    return link && !/^\s*(javascript|data|vbscript):/i.test( link ) ? link : null;
  },

  searchUrl( key , q ) {
    if ( key === "apple" ) return "https://music.apple.com/" + this.country + "/search?term=" + q.plain;
    // Field filters instead of free text keep a short title from landing on a
    // band of the same name.
    if ( key === "spotify" ) return "https://open.spotify.com/search/" + q.filtered;
    return "https://www.youtube.com/results?search_query=" + q.plain;
  },

  // A double quote or a colon out of a title like "Suite: Judy Blue Eyes" is
  // Spotify field-filter syntax, and would quietly break the query.
  searchTerm( value ) {
    return String( value == null ? "" : value ).replace( /[":]/g , " " ).replace( /\s+/g , " " ).trim();
  },

  // The station's album field is the weakest of the three, and a bad album
  // name does not just fail to help: it removes the right answer from the
  // results. It is cut off at 64 characters mid-word, "Single" stands in for
  // "no album", and most of the rest are compilation and box-set titles no
  // service filed the track under. So the album is searched with only when it
  // looks like a real one. Dropping a real album costs nothing (the search
  // falls back to artist and title); keeping a wrong one hides the song.
  feedAlbumCap: 64,
  notAnAlbum: /^(single|singles|unknown|n\/?a|various artists|various)$/i,
  compilation: new RegExp( [
    "\\b(disc|cd)\\s*\\d" , "\\bvol\\.?\\s*\\d+" ,
    "greatest hits" , "best of" , "\\bhits\\b" ,
    "collection" , "anthology" , "essential" , "compilation" ,
    "\\bsingles?\\b" , "various artists" ,
    "\\bclassics?\\b" , "chartbusters" , "\\bmasters\\b" ,
    "\\bcomplete\\b" , "\\bdefinitive\\b" , "\\bultimate\\b" ,
    "\\bretrospective\\b" , "\\bbox\\b" , "anniversary" ,
    // A year or a decade in an album title nearly always names a period.
    "\\b(19|20)\\d{2}\\b" , "\\b'?\\d0s\\b" ,
    "\\b(fifties|sixties|seventies|eighties)\\b" ,
  ].join( "|" ) , "i" ),

  usableAlbum( album , title ) {
    const raw = String( album == null ? "" : album ).trim();
    const value = this.searchTerm( raw );
    if ( !value ) return "";
    // Length is checked on the raw string: that is what the feed truncated.
    if ( raw.length >= this.feedAlbumCap ) return "";
    if ( this.notAnAlbum.test( value ) || this.compilation.test( value ) ) return "";
    // An "album" equal to the track name is a single, already covered by title.
    if ( value.toLowerCase() === title.toLowerCase() ) return "";
    return value;
  },

  // The row of service buttons for a track. size is "sm" in a row and "md" on
  // the now-playing card.
  links( item ) {
    const title = this.searchTerm( item.title );
    if ( !title ) return null;
    const artist = this.searchTerm( item.artist );
    const album = this.usableAlbum( item.album , title );
    const q = {
      plain: encodeURIComponent( [ artist , title , album ].filter( Boolean ).join( " " ) ),
      filtered: encodeURIComponent( "track:" + title + ( artist ? " artist:" + artist : "" ) + ( album ? " album:" + album : "" ) ),
    };
    let what = artist ? I18n.fill( "history.what_by" , { title: title , artist: artist } ) : title;
    if ( album ) what = I18n.fill( "history.what_album" , { what: what , album: album } );

    return Dom.el( "div" , { class: "d-flex flex-wrap align-items-center gap-1" , children: this.order.map( ( key ) => {
      const direct = this.serviceLink( item , key );
      const url = direct || this.searchUrl( key , q );
      const service = I18n.get( "services." + key );
      const label = I18n.fill( direct ? "history.link_open" : "history.link_search" , { what: what , service: service } );
      const attrs = { href: url , title: label , "aria-label": label };
      // A new tab is right for a page and wrong for a custom scheme: the scheme
      // hands off to the app and leaves the tab it opened empty.
      if ( /^https?:/i.test( url ) ) {
        attrs.target = "_blank";
        attrs.rel = "noopener noreferrer";
      }
      return Dom.el( "a" , {
        class: "btn btn-sm " + ( direct ? "btn-outline-primary" : "btn-outline-secondary" ),
        attrs: attrs,
        children: [ Dom.el( "i" , { class: "bi " + this.icons[ key ] , attrs: { "aria-hidden": "true" } } ) ],
      } );
    } ) } );
  },

  // Identifies a track the same way the server counts one, so a repeat play can
  // update the rows already on screen.
  trackKey( item ) {
    return [ item.title , item.artist , item.album ].join( "\u001f" );
  },

  params( extra ) {
    return { q: this.q , show: this.show , ...extra };
  },

  // ---------- drawing ----------

  // Album art, with the archive-wide play count in its corner so the row keeps
  // its height. Singles stay quiet; a track played more than once takes the
  // accent.
  art( cover , count , large ) {
    const holder = Dom.el( "div" , {
      class: "history-art d-flex align-items-center justify-content-center text-body-secondary" + ( large ? " history-art-lg" : "" ),
      children: [ Dom.el( "i" , { class: "bi bi-disc fs-4" , attrs: { "aria-hidden": "true" } } ) ],
    } );
    if ( cover ) {
      // Through the server, which caches it: the page may only load same-origin images.
      const image = Dom.el( "img" , { attrs: { src: "/api/history/cover?src=" + encodeURIComponent( cover ) , alt: "" , loading: "lazy" } } );
      image.addEventListener( "error" , () => image.remove() );
      holder.appendChild( image );
    }
    if ( count ) {
      const title = count === 1 ? I18n.get( "history.plays_title_one" ) : I18n.fill( "history.plays_title_many" , { n: this.num( count ) } );
      holder.appendChild( Dom.el( "span" , {
        class: "badge rounded-pill position-absolute bottom-0 end-0 m-1 " + ( count > 1 ? "text-bg-primary" : "text-bg-secondary" ),
        text: this.num( count ),
        attrs: { title: title },
      } ) );
    }
    return holder;
  },

  // Both orders draw the same row. Sorted by play count the list has no day
  // headings to date it, so the time slot carries the date of the track's most
  // recent play instead of a bare clock reading that could be any day at all.
  row( item ) {
    const when = new Date( item.playedAtUtc );
    const extras = [ this.links( item ) ];
    if ( item.show ) extras.push( Dom.el( "span" , { class: "badge text-bg-secondary text-truncate history-show" , text: item.show , attrs: { title: item.show } } ) );
    const main = Dom.el( "div" , { class: "col overflow-hidden" , children: [
      Dom.el( "div" , { class: "fw-semibold text-truncate" , text: item.title || I18n.get( "history.untitled" ) } ),
      item.artist ? Dom.el( "div" , { class: "small text-body-secondary text-truncate" , text: item.artist } ) : null,
      item.album ? Dom.el( "div" , { class: "small text-body-secondary text-truncate" , text: item.album } ) : null,
      Dom.el( "div" , { class: "d-flex flex-wrap align-items-center gap-2 mt-1" , children: extras.filter( Boolean ) } ),
    ].filter( Boolean ) } );
    const ago = Dom.el( "div" , { class: "small text-body-secondary text-nowrap" , text: this.relTime( item.playedAtUtc ) , attrs: { "data-played": item.playedAtUtc } } );
    const side = Dom.el( "div" , { class: "col-auto text-end" , children: [
      Dom.el( "div" , { class: "fw-semibold small text-nowrap" , text: ( this.sort === "plays" ? this.fmtDate : this.fmtClock ).format( when ) } ),
      ago,
    ] } );
    const row = Dom.el( "li" , { class: "list-group-item" + ( this.newIds.has( item.id ) ? " list-group-item-primary" : "" ) , children: [
      Dom.el( "div" , { class: "row g-3 align-items-center flex-nowrap" , children: [
        Dom.el( "div" , { class: "col-auto" , children: [ this.art( item.cover , item.playCount ) ] } ),
        main,
        side,
      ] } ),
    ] } );
    if ( this.newIds.has( item.id ) ) window.setTimeout( () => row.classList.remove( "list-group-item-primary" ) , 4000 );
    return row;
  },

  // The nodes for items, with a day heading wherever the day changes. Only the
  // chronological order has days to break on; by play count the neighbours are
  // unrelated in time. lastDay carries over, so a page appended under the last
  // one does not repeat its heading.
  rows( items ) {
    const nodes = [];
    items.forEach( ( item ) => {
      if ( this.sort === "recent" ) {
        const key = ( item.playedAtEt || "" ).slice( 0 , 10 );
        if ( key && key !== this.lastDay ) {
          this.lastDay = key;
          nodes.push( Dom.el( "li" , { class: "list-group-item bg-body-tertiary small fw-semibold text-uppercase text-body-secondary history-day" , text: this.dayLabel( key ) } ) );
        }
      }
      nodes.push( this.row( item ) );
    } );
    return nodes;
  },

  // Everything in this.items, drawn again in one step.
  redraw() {
    this.lastDay = null;
    Dom.swap( this.list , ...this.rows( this.items ) );
    this.newIds.clear();
    this.drawNowPlaying();
    this.drawChrome();
  },

  // What sits around the list: the empty state, "Load more", the counts.
  drawChrome() {
    const empty = this.items.length === 0 && !this.loading;
    Dom.show( Dom.get( "history-empty" ) , empty );
    const more = Dom.get( "history-load-more" );
    Dom.show( more , this.hasMore );
    if ( this.hasMore ) Dom.text( more , I18n.fill( "history.load_more" , { left: this.num( this.total - this.items.length ) } ) );

    const unit = this.sort === "recent" ? ( this.total === 1 ? "play" : "plays" ) : ( this.total === 1 ? "track" : "tracks" );
    const parts = [ I18n.fill( "history.meta" , { shown: this.num( this.items.length ) , total: this.num( this.total ) , unit: I18n.get( "history.unit_" + unit ) } ) ];
    if ( this.q ) parts.push( I18n.fill( "history.meta_query" , { q: this.q } ) );
    if ( this.show ) parts.push( I18n.fill( "history.meta_show" , { show: this.show } ) );
    Dom.text( Dom.get( "history-meta" ) , parts.join( " " ) );
  },

  // The card is patched once a second to keep "3m ago" and the progress bar
  // honest. Rebuilding it that often would rebuild the image too, which makes
  // the artwork flash on mobile Safari. So the markup is built once per track
  // and only its live parts change afterwards, and only when they differ.
  buildNowPlaying( item ) {
    const card = this.now = { id: item.id };
    card.badge = Dom.el( "span" , { class: "badge" } );
    card.sub = Dom.el( "p" , { class: "small text-body-secondary mb-2" } );
    card.plays = Dom.el( "p" , { class: "mb-2" } );
    card.bar = Dom.el( "div" , { class: "progress-bar" , attrs: { role: "progressbar" , "aria-valuemin": "0" , "aria-valuemax": "100" } } );
    card.progress = Dom.el( "div" , { class: "progress history-progress" , children: [ card.bar ] } );
    const links = this.links( item );
    const row = Dom.el( "div" , { class: "row g-3 align-items-center" , children: [
      Dom.el( "div" , { class: "col-auto" , children: [ this.art( item.cover , 0 , true ) ] } ),
      Dom.el( "div" , { class: "col overflow-hidden" , children: [
        Dom.el( "div" , { class: "mb-1" , children: [ card.badge ] } ),
        Dom.el( "h3" , { class: "h4 mb-1" , text: item.title || I18n.get( "history.untitled" ) } ),
        item.artist ? Dom.el( "p" , { class: "mb-1" , text: item.artist } ) : null,
        card.sub,
        card.plays,
        links,
      ].filter( Boolean ) } ),
      Dom.el( "div" , { class: "col-12" , children: [ card.progress ] } ),
    ] } );
    Dom.swap( Dom.get( "history-now-body" ) , row );
  },

  drawNowPlaying() {
    const item = this.nowPlaying;
    const holder = Dom.get( "history-now" );
    if ( !item ) {
      Dom.show( holder , false );
      this.now = { id: null };
      return;
    }
    Dom.show( holder , true );
    if ( this.now.id !== item.id ) this.buildNowPlaying( item );
    const card = this.now;

    const elapsed = ( Date.now() - new Date( item.playedAtUtc ).getTime() ) / 1000;
    const onAir = item.duration ? elapsed < item.duration : elapsed < 360;
    // Every write below is guarded: in the steady state this runs once a second
    // with nothing to say, and writing identical text still dirties the card.
    if ( card.onAir !== onAir ) {
      card.onAir = onAir;
      card.badge.className = "badge " + ( onAir ? "text-bg-primary" : "text-bg-secondary" );
      Dom.swap( card.badge , ...( onAir ? [ Dom.el( "i" , { class: "bi bi-soundwave me-1" , attrs: { "aria-hidden": "true" } } ) ] : [] ) , document.createTextNode( I18n.get( onAir ? "history.now_on_air" : "history.now_last" ) ) );
    }

    const parts = [ this.fmtClock.format( new Date( item.playedAtUtc ) ) + " " + this.zoneAbbr() , this.relTime( item.playedAtUtc ) ];
    if ( item.show ) parts.push( item.show );
    const sub = parts.join( " · " );
    if ( card.subText !== sub ) {
      card.subText = sub;
      card.sub.textContent = sub;
    }

    if ( card.playCount !== item.playCount ) {
      card.playCount = item.playCount;
      Dom.show( card.plays , Boolean( item.playCount ) );
      if ( item.playCount ) {
        card.plays.replaceChildren( Dom.el( "span" , {
          class: "badge text-bg-primary" ,
          text: item.playCount > 1 ? I18n.fill( "history.now_plays" , { n: this.num( item.playCount ) } ) : I18n.get( "history.now_first" ),
        } ) );
      }
    }

    const showBar = Boolean( onAir && item.duration );
    if ( card.showBar !== showBar ) {
      card.showBar = showBar;
      Dom.show( card.progress , showBar );
    }
    if ( showBar ) {
      const percent = Math.round( Math.max( 0 , Math.min( 1 , elapsed / item.duration ) ) * 1000 ) / 10;
      if ( card.percent !== percent ) {
        card.percent = percent;
        card.bar.style.width = percent + "%";
        card.bar.setAttribute( "aria-valuenow" , String( Math.round( percent ) ) );
      }
    }
  },

  // The show filter: "All shows" and one button per show with its count. Built
  // only when the list of shows changes; picking one flips the checked radio.
  drawShows( shows ) {
    // A new play only changes the counts: those are updated where they are, so
    // the buttons keep their place and focus.
    const signature = JSON.stringify( shows.map( ( show ) => show.name ) );
    if ( signature === this.showsSignature ) {
      shows.forEach( ( show ) => {
        const badge = this.showBadges.get( show.name );
        if ( badge && badge.textContent !== this.num( show.playCount ) ) badge.textContent = this.num( show.playCount );
      } );
      return;
    }
    this.showsSignature = signature;
    this.showBadges = new Map();
    const all = [ { name: "" , playCount: null } ].concat( shows );
    Dom.swap( Dom.get( "history-shows" ) , ...all.flatMap( ( show , index ) => {
      const id = "history-show-" + index;
      const input = Dom.el( "input" , { class: "btn-check" , attrs: { type: "radio" , name: "history-show" , id: id , value: show.name , autocomplete: "off" } } );
      input.checked = show.name === this.show;
      const badge = show.playCount === null ? null : Dom.el( "span" , { class: "badge text-bg-secondary ms-1" , text: this.num( show.playCount ) } );
      if ( badge ) this.showBadges.set( show.name , badge );
      const label = Dom.el( "label" , { class: "btn btn-sm btn-outline-secondary rounded-pill" , attrs: { for: id } , children: [
        Dom.el( "span" , { text: show.name === "" ? I18n.get( "history.shows_all" ) : show.name } ),
        badge,
      ].filter( Boolean ) } );
      return [ input , label ];
    } ) );
  },

  markShow() {
    Dom.all( 'input[name="history-show"]' ).forEach( ( input ) => { input.checked = input.value === this.show; } );
  },

  // ---------- loading ----------

  // reset starts over (a new sort, search or show); otherwise the next page is
  // added under the rows already there. A reset keeps the old rows on screen
  // until the new ones are in, then swaps, so the page never shortens while it
  // waits. A reset preempts a load in flight: the token discards the loser.
  async load( reset ) {
    if ( this.loading && !reset ) return;
    this.loading = true;
    const token = ++this.token;
    const offset = reset ? 0 : this.items.length;
    if ( reset ) {
      this.stale = false;
      this.pending = [];
      Dom.show( Dom.get( "history-skeleton" ) , this.items.length === 0 );
      this.list.setAttribute( "aria-busy" , "true" );
    }

    let data;
    try {
      data = await Api.historyPlays( this.params( { limit: this.pageSize , offset: offset , order: this.sort } ) );
    } catch ( error ) {
      if ( token !== this.token ) return;
      this.loading = false;
      Dom.show( Dom.get( "history-skeleton" ) , false );
      this.list.removeAttribute( "aria-busy" );
      Dom.text( Dom.get( "history-meta" ) , I18n.fill( "history.load_failed" , { error: error.message } ) );
      return;
    }
    if ( token !== this.token ) return;

    this.total = data.total;
    this.hasMore = data.hasMore;
    this.loading = false;
    Dom.show( Dom.get( "history-skeleton" ) , false );
    this.list.removeAttribute( "aria-busy" );
    if ( reset ) {
      this.items = data.items;
      this.lastDay = null;
      Dom.swap( this.list , ...this.rows( this.items ) );
    } else {
      this.items = this.items.concat( data.items );
      this.list.append( ...this.rows( data.items ) );
    }
    this.drawChrome();
  },

  async loadStatus() {
    let status;
    try {
      status = await Api.historyStatus();
    } catch ( error ) {
      this.drawLive( null );
      return false;
    }
    Dom.text( Dom.get( "history-stat-plays" ) , this.num( status.totalPlays ) );
    Dom.text( Dom.get( "history-stat-tracks" ) , this.num( status.uniqueTracks ) );
    Dom.text( Dom.get( "history-stat-artists" ) , this.num( status.uniqueArtists ) );
    this.drawShows( status.shows );
    this.playlistLimit = status.playlistLimit || this.playlistLimit;
    this.updateExportLinks();

    const listen = Dom.get( "history-listen" );
    Dom.show( listen , Boolean( status.listenUrl ) );
    if ( status.listenUrl && /^https?:\/\//i.test( status.listenUrl ) ) listen.setAttribute( "href" , status.listenUrl );
    else Dom.show( listen , false );

    if ( status.firstPlayedUtc && status.lastPlayedUtc ) {
      Dom.text( Dom.get( "history-footer-range" ) , I18n.fill( "history.footer_range" , {
        from: this.fmtDateShort.format( new Date( status.firstPlayedUtc ) ),
        to: this.fmtDateShort.format( new Date( status.lastPlayedUtc ) ),
      } ) );
    }
    Dom.text( Dom.get( "history-footer-zone" ) , I18n.fill( "history.footer_zone" , { zone: this.zoneAbbr() } ) );
    this.drawLive( status );

    const changed = status.lastPlayedUtc !== this.lastStatusPlayed;
    this.lastStatusPlayed = status.lastPlayedUtc;
    return changed;
  },

  // The "Live" pill: green while the server's last read of the station feed
  // worked and is recent, red when it failed, grey when checking is off or has
  // not succeeded lately.
  drawLive( status ) {
    const pill = Dom.get( "history-live" );
    let tone = "secondary";
    let title = I18n.get( "history.live_unreachable" );
    if ( status ) {
      const refresh = status.refresh || {};
      const now = Date.parse( status.serverTimeUtc ) || Date.now();
      const last = Date.parse( refresh.last_success || "" );
      const recent = Math.max( 300 , ( refresh.interval || 0 ) * 5 ) * 1000;
      if ( refresh.error ) {
        tone = "danger";
        title = I18n.fill( "history.live_error" , { error: refresh.error } );
      } else if ( !refresh.interval ) {
        title = I18n.get( "history.live_off" );
      } else if ( isNaN( last ) ) {
        title = I18n.get( "history.live_waiting" );
      } else if ( now - last > recent ) {
        title = I18n.get( "history.live_stale" );
      } else {
        tone = "success";
        title = I18n.fill( "history.live_ok" , { seconds: refresh.interval } );
      }
    }
    const classes = "badge rounded-pill ms-auto d-inline-flex align-items-center gap-1 text-bg-" + tone;
    if ( pill.className !== classes ) pill.className = classes;
    if ( pill.title !== title ) pill.title = title;
  },

  async loadNowPlaying() {
    try {
      const data = await Api.historyPlays( { limit: 1 } );
      this.nowPlaying = data.items[ 0 ] || null;
      this.drawNowPlaying();
    } catch ( error ) { /* keep the card as it was */ }
  },

  // ---------- new plays ----------

  // New plays are added above the rows already there. If the reader has
  // scrolled down they are held back instead, so the list under their eyes
  // does not shift.
  flushPending() {
    if ( this.pending.length === 0 ) return;
    // A repeat play raises that track's count on the rows already drawn, not
    // just the new one, so carry the server's fresh number onto them:
    // otherwise the same song shows two different counts.
    const fresh = new Map();
    this.pending.forEach( ( item ) => {
      this.newIds.add( item.id );
      if ( item.playCount ) fresh.set( this.trackKey( item ) , item.playCount );
    } );
    this.items.forEach( ( item ) => {
      const bumped = fresh.get( this.trackKey( item ) );
      if ( bumped ) item.playCount = bumped;
    } );
    this.items = this.pending.concat( this.items );
    this.total += this.pending.length;
    this.pending = [];
    this.redraw();
  },

  async fetchNewPlays() {
    const newest = this.items.length ? this.items[ 0 ].playedAtUtc : null;
    if ( !newest ) return this.load( true );
    const known = new Set( this.items.concat( this.pending ).map( ( item ) => item.id ) );
    const data = await Api.historyPlays( this.params( { after: newest , limit: 100 } ) );
    const fresh = data.items.filter( ( item ) => !known.has( item.id ) );
    if ( fresh.length === 0 ) return;

    this.pending = fresh.concat( this.pending );
    if ( window.scrollY < this.topZone ) {
      this.flushPending();
      return;
    }
    const count = this.pending.length;
    Dom.toast( count === 1 ? I18n.get( "history.new_one" ) : I18n.fill( "history.new_many" , { count: count } ) , "ok" , {
      text: I18n.get( "history.new_show" ),
      run: () => {
        this.flushPending();
        Dom.movedOnPurpose();
        window.scrollTo( { top: 0 , behavior: "smooth" } );
      },
    } );
  },

  // Looks at the server's totals, and if a new play has come in, reads it. The
  // event stream calls this the moment plays arrive; a slow timer calls it too.
  // One at a time: a call during another is run once more when that finishes.
  async poll() {
    if ( document.hidden || !this.ready || !this.onScreen() ) return;
    if ( this.polling ) {
      this.pollAgain = true;
      return;
    }
    this.polling = true;
    try {
      const changed = await this.loadStatus();
      if ( !changed ) return;
      await this.loadNowPlaying();
      if ( this.sort === "recent" ) {
        await this.fetchNewPlays();
      } else {
        // Sorted by play count a new play moves a row rather than adding one,
        // so there is nothing to splice in. Refresh in place if the reader is
        // at the top, otherwise wait until they scroll back up: resorting the
        // list under them is worse than counts a minute old.
        this.stale = true;
        if ( window.scrollY < this.topZone ) await this.load( true );
      }
    } catch ( error ) { /* the next event or timer tries again */ } finally {
      this.polling = false;
      if ( this.pollAgain ) {
        this.pollAgain = false;
        this.poll();
      }
    }
  },

  // The event stream is open only while this screen is showing: each one holds
  // a connection, and a browser only gets a few per server.
  followScreen() {
    if ( this.onScreen() ) {
      this.openStream();
      this.poll();
    } else {
      this.closeStream();
    }
  },

  openStream() {
    if ( this.source || !window.EventSource ) return;
    const source = new EventSource( Api.historyEventsPath() );
    source.addEventListener( "plays" , () => this.poll() );
    // A dropped connection retries by itself. CLOSED means the server said no
    // (the session ended, or too many pages are watching): the slow timer
    // keeps the screen current from here.
    source.addEventListener( "error" , () => {
      if ( source.readyState === EventSource.CLOSED ) this.source = null;
    } );
    this.source = source;
  },

  closeStream() {
    if ( this.source ) this.source.close();
    this.source = null;
  },

  // Once a second: the on-air bar, and the "3m ago" under each row.
  tick() {
    if ( document.hidden || !this.onScreen() ) return;
    this.drawNowPlaying();
    Dom.all( "[data-played]" , this.list ).forEach( ( node ) => {
      const text = this.relTime( node.getAttribute( "data-played" ) );
      if ( node.textContent !== text ) node.textContent = text;
    } );
  },

  // ---------- export ----------

  updateExportLinks() {
    const filters = { q: this.q , show: this.show };
    Dom.get( "history-dl-history" ).setAttribute( "href" , Api.historyExportPath( "history.csv" , filters ) );
    Dom.get( "history-dl-summary" ).setAttribute( "href" , Api.historyExportPath( "summary.csv" , filters ) );
    Dom.get( "history-dl-playlist" ).setAttribute( "href" , Api.historyExportPath( "playlist.csv" , filters ) );
    Dom.get( "history-dl-m3u" ).setAttribute( "href" , Api.historyExportPath( "playlist.m3u8" , { ...filters , limit: this.playlistLimit } ) );
    Dom.text( Dom.get( "history-dl-m3u-note" ) , I18n.fill( "history.dl_m3u_note" , { limit: this.playlistLimit } ) );

    const filtered = Boolean( this.q || this.show );
    const note = Dom.get( "history-export-filtered" );
    Dom.text( note , filtered ? I18n.get( "history.export_filtered" ) : "" );
    Dom.show( note , filtered );
    // Both come from what is matched, and are worked out when the menu opens.
    Dom.show( Dom.get( "history-dl-youtube" ) , false );
    Dom.show( Dom.get( "history-export-pending" ) , false );
  },

  // One request, and only when the export menu is opened.
  async refreshPlaylistState() {
    let data;
    try {
      data = await Api.historyPlaylist( this.params( { limit: this.playlistLimit } ) );
    } catch ( error ) {
      return;
    }
    Dom.text( Dom.get( "history-dl-m3u-note" ) , I18n.fill( "history.dl_m3u_matched" , { count: this.num( data.playable ) } ) );
    // Needs no key and no account: YouTube builds a temporary playlist
    // straight from the ids in the address. Hidden until some are matched.
    const youtube = Dom.get( "history-dl-youtube" );
    const ok = Boolean( data.youtubeInstantUrl ) && /^https:\/\//i.test( data.youtubeInstantUrl );
    if ( ok ) youtube.setAttribute( "href" , data.youtubeInstantUrl );
    Dom.show( youtube , ok );
    // Says why a playlist is shorter than the archive, which is otherwise the
    // app's most confusing silence.
    const pending = Dom.get( "history-export-pending" );
    Dom.text( pending , data.unresolved ? I18n.fill( "history.export_pending" , { pending: this.num( data.unresolved ) , tracks: this.num( data.tracks ) } ) : "" );
    Dom.show( pending , Boolean( data.unresolved ) );
  },
};
