// How the song buttons on the History screen open a song: in the app (the
// service's own address, spotify:track:...) or on the web (an https link,
// which still opens the app where it is installed). Kept in this browser, in
// the same localStorage key the old page used, and shown as a card on Account.
//
// Changing it sends a "linkstyle" event on window so the History screen
// writes its links again.
const LinkStyle = {
  storageKey: "wswo-link-style",
  fallback: "uri",
  // What was picked on this page, for where storage is blocked.
  chosen: null,

  // "uri" or "url".
  get() {
    if ( this.chosen ) return this.chosen;
    try {
      const saved = window.localStorage.getItem( this.storageKey );
      if ( saved === "uri" || saved === "url" ) return saved;
    } catch ( error ) { /* storage blocked: the default stands */ }
    return this.fallback;
  },

  init() {
    const current = this.get();
    Dom.all( 'input[name="link-style"]' ).forEach( ( input ) => {
      input.checked = input.value === current;
      input.addEventListener( "change" , () => {
        if ( !input.checked ) return;
        this.chosen = input.value;
        try {
          window.localStorage.setItem( this.storageKey , input.value );
        } catch ( error ) { /* not remembered, but this page still follows it */ }
        window.dispatchEvent( new CustomEvent( "linkstyle" , { detail: { style: input.value } } ) );
      } );
    } );
  },
};
