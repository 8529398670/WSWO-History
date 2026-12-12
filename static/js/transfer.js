// The Import / export screen (the owner, or an instance admin, inside an
// instance: each instance has its own archive): the whole archive as a
// history.db to download, and a history.db or "Every play" CSV merged into
// the archive. app.js calls Transfer.init( me ); only they get past the first
// line, and the server answers anyone else's call with a 404 regardless.
//
// An import is an ordinary upload (Api.createFile and its pieces, sent the way
// the Files screen sends them), then one call that merges it and deletes the
// upload. The merge only adds, so it asks once and has no Undo.
const Transfer = {
  busy: false,

  init( me ) {
    // The archive and its keys are each instance's own: control has none.
    // A view link or a viewer only looks, so neither gets import and export.
    const runsInstance = ( me.is_owner || me.account_role === "instance_admin" ) && me.role !== "viewer" && !me.viewing;
    if ( !runsInstance || me.scope === "c" ) return;
    Dom.show( Dom.get( "transfer-panel" ) , true );
    const input = Dom.get( "transfer-input" );
    const button = Dom.get( "transfer-import" );
    if ( me.files_enabled === false ) {
      input.disabled = true;
      Dom.text( Dom.get( "transfer-input-help" ) , I18n.get( "transfer.files_off" ) );
    }
    input.addEventListener( "change" , () => { button.disabled = !input.files.length; } );
    Dom.onPress( button , () => this.onImport() );
    window.addEventListener( "beforeunload" , ( event ) => {
      if ( this.busy ) event.preventDefault();
    } );
    window.addEventListener( "nav" , () => {
      if ( Nav.current() === "transfer" ) this.refreshCounts();
    } );
  },

  num( value ) {
    return Number( value || 0 ).toLocaleString();
  },

  async refreshCounts() {
    try {
      const status = await Api.historyStatus();
      Dom.text( Dom.get( "transfer-counts" ) , I18n.fill( "transfer.counts" , {
        plays: this.num( status.totalPlays ) , tracks: this.num( status.uniqueTracks ) } ) );
    } catch ( error ) {
      Dom.text( Dom.get( "transfer-counts" ) , "" );
    }
  },

  progress( text , done , total ) {
    Dom.show( Dom.get( "transfer-progress-box" ) , text !== null );
    if ( text === null ) return;
    Dom.text( Dom.get( "transfer-progress-text" ) , text );
    const bar = Dom.get( "transfer-progress" );
    // No value: an indeterminate bar while the server merges.
    if ( total ) {
      bar.max = total;
      bar.value = done;
    } else {
      bar.removeAttribute( "value" );
    }
  },

  async onImport() {
    const input = Dom.get( "transfer-input" );
    const file = input.files[ 0 ];
    if ( !file || this.busy ) return;
    if ( !await Dom.confirm( I18n.fill( "transfer.confirm" , { name: file.name } ) ) ) return;
    Dom.show( Dom.get( "transfer-result" ) , false );
    Dom.show( Dom.get( "transfer-problem" ) , false );
    this.busy = true;
    let created = null;
    try {
      this.progress( I18n.fill( "transfer.uploading" , { name: file.name , done: Files.size( 0 ) , size: Files.size( file.size ) } ) , 0 , file.size );
      created = await Api.createFile( file.name , file.size , file.type || "application/octet-stream" );
      let next = 0;
      while ( next < created.chunks ) {
        next = await Files.sendPiece( created , file , next );
        const done = Math.min( next * created.chunk_bytes , file.size );
        this.progress( I18n.fill( "transfer.uploading" , { name: file.name , done: Files.size( done ) , size: Files.size( file.size ) } ) , done , file.size );
      }
      await Api.finishFile( created.id );
      this.progress( I18n.get( "transfer.merging" ) , 0 , 0 );
      const result = await Api.importHistory( created.id );
      created = null; // the server deleted the upload
      this.showResult( result );
      input.value = "";
      Dom.get( "transfer-import" ).disabled = true;
      await this.refreshCounts();
    } catch ( error ) {
      const problem = Dom.get( "transfer-problem" );
      Dom.text( problem , I18n.get( "transfer.failed" ) + " " + error.message );
      Dom.show( problem , true );
    } finally {
      // An upload that never got merged would hold quota until the sweep.
      if ( created ) await Api.deleteFile( created.id ).catch( () => {} );
      this.progress( null );
      this.busy = false;
    }
  },

  showResult( result ) {
    const box = Dom.get( "transfer-result" );
    Dom.text( box , I18n.fill( "transfer.result" , {
      kind: I18n.get( "transfer.kind_" + result.kind ),
      plays: this.num( result.plays ),
      added: this.num( result.added ),
      skipped: this.num( result.skipped ),
      links: this.num( result.links ),
      total: this.num( result.total ),
    } ) );
    Dom.show( box , true );
  },
};
