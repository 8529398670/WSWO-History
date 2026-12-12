// Live screens: a screen hears that what it shows has changed, and reads it
// again, with no timer.
//
//   Changes.watch( "jobs" , { screen: "jobs" , refresh: () => Jobs.refresh() } );
//
// and on the server, wherever jobs change: handlers.Changes.Tell( scope , "jobs" ).
//
// The server sends a nudge, never the data: the topic's name only. The screen
// reads its list through the route it always uses, so access checks, paging
// and search stay in one place, and a lost nudge costs nothing. See
// server/changes (app/core/changes.py) and references/architecture.md.
//
// What this file takes care of, so a screen does not have to:
//
//   - One stream for the whole tab, carrying every topic watched, because a
//     browser allows only about six connections per server over HTTP/1.1.
//   - A burst of nudges is one refresh: at most one per waitMs per watcher, and
//     the last nudge always gets one.
//   - A screen that is not showing is not refreshed; it is marked, and
//     refreshed when it is opened. Nor while hold() says no (a row being
//     edited, an open dialog): it is tried again after waitMs.
//   - A hidden tab closes its stream after hiddenMs, and opens it again when
//     shown. The server's first event on every connection is "changed", which
//     refreshes whatever is showing, so nothing that happened in between is
//     missed.
//   - The stream dropping retries by itself. Refused outright (signed out, or
//     too many pages open), it tries again after retryMs; until then every
//     watcher counts as changed whenever its screen is opened, which is how
//     the screens behaved before.
const Changes = {
  // A burst of nudges within this is one refresh.
  waitMs: 1000,
  // How long a hidden tab keeps its stream, so a quick switch away and back
  // does not reconnect.
  hiddenMs: 30 * 1000,
  // How long to wait before asking again after the server refused the stream.
  retryMs: 60 * 1000,
  watchers: [],
  source: null,
  ready: false,
  // The stream is up: a watcher's screen opening without a nudge needs nothing.
  connected: false,
  // The topics the open stream was asked for, to know when a new watcher needs
  // a new one.
  asked: "",
  hiddenTimer: null,
  retryTimer: null,
  openTimer: null,

  init() {
    this.ready = true;
    window.addEventListener( "nav" , () => this.flush() );
    document.addEventListener( "visibilitychange" , () => this.onVisibility() );
    this.soon();
  },

  // watch( topic , { refresh , screen , hold } ): call refresh() when topic
  // changes. screen is the data-view name the watcher lives on, if any: it is
  // refreshed only while that screen is showing. hold(), if given, returns
  // true while a refresh would get in the way. refresh may return a promise.
  // Returns a function that stops watching.
  watch( topic , options ) {
    const watcher = {
      topic: topic,
      refresh: options.refresh,
      screen: options.screen || null,
      hold: options.hold || null,
      due: false,
      busy: false,
      last: 0,
      timer: null,
    };
    this.watchers.push( watcher );
    this.soon();
    return () => {
      window.clearTimeout( watcher.timer );
      this.watchers = this.watchers.filter( ( other ) => other !== watcher );
      this.soon();
    };
  },

  topics() {
    return Array.from( new Set( this.watchers.map( ( watcher ) => watcher.topic ) ) ).sort().join( "," );
  },

  // Screens call watch() one after another while the page starts, so the
  // stream is opened once they are done rather than once for each.
  soon() {
    if ( !this.ready || this.openTimer ) return;
    this.openTimer = window.setTimeout( () => {
      this.openTimer = null;
      this.connect();
    } , 0 );
  },

  connect() {
    const topics = this.topics();
    if ( this.source && topics === this.asked ) return;
    this.close();
    if ( topics === "" || document.hidden ) return;
    const source = new EventSource( Api.changesPath( topics ) );
    // "changed" comes first on every connection, and after the server had to
    // drop a nudge: everything may have changed.
    source.addEventListener( "changed" , () => {
      this.connected = true;
      this.watchers.forEach( ( watcher ) => this.mark( watcher ) );
    } );
    source.addEventListener( "change" , ( event ) => {
      this.watchers.forEach( ( watcher ) => {
        if ( watcher.topic === event.data ) this.mark( watcher );
      } );
    } );
    // A dropped connection retries by itself, and its "changed" catches up.
    // CLOSED is the server saying no: try again later.
    source.addEventListener( "error" , () => {
      this.connected = false;
      if ( source.readyState !== EventSource.CLOSED ) return;
      this.close();
      this.retryTimer = window.setTimeout( () => {
        this.retryTimer = null;
        this.connect();
      } , this.retryMs );
    } );
    this.source = source;
    this.asked = topics;
  },

  close() {
    if ( this.source ) this.source.close();
    this.source = null;
    this.asked = "";
    this.connected = false;
    window.clearTimeout( this.retryTimer );
    this.retryTimer = null;
  },

  onVisibility() {
    window.clearTimeout( this.hiddenTimer );
    this.hiddenTimer = null;
    if ( document.hidden ) {
      this.hiddenTimer = window.setTimeout( () => this.close() , this.hiddenMs );
      return;
    }
    if ( !this.source && !this.retryTimer ) this.connect();
  },

  showing( watcher ) {
    return !watcher.screen || Nav.current() === watcher.screen;
  },

  mark( watcher ) {
    watcher.due = true;
    this.schedule( watcher );
  },

  // A screen was opened: whatever changed while it was away is read now. With
  // no stream, nothing would say so, so every watcher counts as changed.
  flush() {
    this.watchers.forEach( ( watcher ) => {
      if ( !this.connected ) watcher.due = true;
      if ( watcher.due ) this.schedule( watcher );
    } );
  },

  schedule( watcher ) {
    if ( watcher.timer || !this.showing( watcher ) ) return;
    const wait = Math.max( 0 , watcher.last + this.waitMs - Date.now() );
    watcher.timer = window.setTimeout( () => this.run( watcher ) , wait );
  },

  async run( watcher ) {
    watcher.timer = null;
    if ( !watcher.due || !this.showing( watcher ) ) return;
    // Still busy with the last one, or something on screen would be lost: the
    // due mark stays, and it is tried again.
    if ( watcher.busy || ( watcher.hold && watcher.hold() ) ) {
      watcher.timer = window.setTimeout( () => this.run( watcher ) , this.waitMs );
      return;
    }
    watcher.due = false;
    watcher.busy = true;
    watcher.last = Date.now();
    try {
      await watcher.refresh();
    } catch ( error ) {
      // The screen's own refresh reports its errors; one failing must not
      // stop the next nudge.
    } finally {
      watcher.busy = false;
    }
  },
};
