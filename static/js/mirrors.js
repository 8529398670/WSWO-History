// Mirrors (admin only): one account's data kept copied into another's. A card
// under the Users table, from a row's Mirrors button, lists the mirrors that
// account is on, with Sync now and Delete on each and a dialog to add one.
// app.js calls Mirrors.init() once an admin's Users screen is shown; the
// server checks the role again on every call.
const Mirrors = {
  // Whose mirrors are open under the Users table.
  shownFor: null,
  // Display names by account id, from the user list the dialog offers.
  names: {},
  // The accounts a mirror may join: people, not the owner (the server
  // refuses the rest with a 409).
  mirrorable: {},

  init() {
    Dom.get( "user-mirrors-close" ).addEventListener( "click" , () => this.closeFor() );
  },

  async showFor( user ) {
    if ( !this.shownFor || this.shownFor.id !== user.id ) Dom.clear( Dom.get( "user-mirrors-body" ) );
    this.shownFor = user;
    Dom.text( Dom.get( "user-mirrors-heading" ) , I18n.get( "mirrors.heading" ).replace( "{name}" , () => user.display_name ) );
    Dom.show( Dom.get( "user-mirrors" ) , true );
    await this.draw( user );
    Dom.reveal( Dom.get( "user-mirrors" ) );
  },

  closeFor() {
    this.shownFor = null;
    Dom.clear( Dom.get( "user-mirrors-body" ) );
    Dom.show( Dom.get( "user-mirrors" ) , false );
  },

  // Every account, a page at a time, for the "other account" picker.
  async accounts() {
    const found = [];
    let offset;
    for ( let pages = 0 ; pages < 50 ; pages += 1 ) {
      const page = await Api.listUsers( offset , {} );
      page.users.forEach( ( user ) => {
        found.push( user );
        this.names[ user.id ] = user.display_name;
        this.mirrorable[ user.id ] = user.kind === "person" && !user.owner;
      } );
      if ( page.next === null || page.next === undefined ) break;
      offset = page.next;
    }
    return found;
  },

  nameOf( id ) {
    return this.names[ id ] || I18n.get( "mirrors.unknown_account" ).replace( "{id}" , String( id ) );
  },

  async draw( user ) {
    const mount = Dom.get( "user-mirrors-body" );
    let mirrors = [];
    try {
      await this.accounts();
      mirrors = ( await Api.mirrors( user.id ) ).mirrors || [];
    } catch ( error ) {
      App.showError( error.message );
      return;
    }
    const add = Dom.el( "button" , {
      class: "btn btn-outline-secondary",
      text: I18n.get( "mirrors.create_button" ),
      on: { click: () => this.onCreate( user ) },
    } );
    const list = mirrors.length === 0
      ? Dom.el( "p" , { class: "text-body-secondary mt-3 mb-0" , text: I18n.get( "mirrors.empty" ) } )
      : Dom.el( "div" , { class: "mt-3 d-grid gap-3" , children: mirrors.map( ( mirror ) => this.item( user , mirror ) ) } );
    mount.replaceChildren( Dom.el( "p" , { class: "text-body-secondary" , text: I18n.get( "mirrors.description" ) } ) , add , list );
  },

  direction( user , mirror ) {
    const outgoing = mirror.from_user_id === user.id;
    const other = this.nameOf( outgoing ? mirror.to_user_id : mirror.from_user_id );
    const key = outgoing ? "mirrors.direction_to" : "mirrors.direction_from";
    return I18n.get( key ).replace( "{name}" , () => user.display_name ).replace( "{other}" , () => other );
  },

  // One mirror: direction and badges, when it last synced, what that copied,
  // what it leaves out, and its buttons.
  item( user , mirror ) {
    const title = [ Dom.el( "strong" , { text: this.direction( user , mirror ) } ) ];
    if ( mirror.two_way ) title.push( Dom.el( "span" , { class: "ms-2" , children: [ Dom.badge( I18n.get( "mirrors.two_way_badge" ) , "info" ) ] } ) );
    title.push( Dom.el( "span" , { class: "ms-2" , children: [ Dom.badge( I18n.get( "mirrors.clash_" + mirror.on_name_clash ) , "secondary" ) ] } ) );

    const synced = !mirror.last_sync_at
      ? Dom.el( "span" , { text: I18n.get( "mirrors.never_synced" ) } )
      : Dom.el( "span" , { text: I18n.get( "mirrors.last_sync" ).replace( "{time}" , () => new Date( mirror.last_sync_at ).toLocaleString() ) } );
    const body = [
      Dom.el( "div" , { children: title } ),
      Dom.el( "div" , { class: "small text-body-secondary" , children: [ synced ] } ),
    ];
    ( mirror.last_report || [] ).forEach( ( part ) => {
      body.push( Dom.el( "div" , { class: "small" , text: I18n.get( "mirrors.report_line" )
        .replace( "{name}" , () => part.name )
        .replace( "{copied}" , String( part.copied ) )
        .replace( "{updated}" , String( part.updated ) )
        .replace( "{deleted}" , String( part.deleted ) )
        .replace( "{conflicts}" , String( part.conflicts ) )
        .replace( "{skipped}" , String( part.skipped ) ) } ) );
    } );
    const left = mirror.not_mirrored || [];
    if ( left.length > 0 ) {
      body.push( Dom.el( "div" , { class: "small text-body-secondary mt-1" , text: I18n.get( "mirrors.not_mirrored_heading" ) } ) );
      left.forEach( ( part ) => {
        body.push( Dom.el( "div" , { class: "small text-body-secondary" , text: I18n.get( "mirrors.not_mirrored_line" )
          .replace( "{name}" , () => part.name ).replace( "{reason}" , () => part.reason ) } ) );
      } );
    }
    if ( mirror.last_error ) {
      body.push( Dom.el( "div" , { class: "small text-danger mt-1" , text: I18n.get( "mirrors.error_label" ).replace( "{error}" , () => mirror.last_error ) } ) );
    }

    const sync = Dom.el( "button" , {
      class: "btn btn-sm btn-outline-secondary text-nowrap",
      text: I18n.get( "mirrors.sync_button" ),
      on: { click: async () => {
        try {
          await Api.syncMirror( mirror.id );
          Dom.toast( I18n.get( "mirrors.synced_toast" ) , "ok" );
        } catch ( error ) { App.showError( error.message ); }
        await this.draw( user );
      } },
    } );
    const remove = Dom.el( "button" , {
      class: "btn btn-sm btn-outline-danger text-nowrap",
      text: I18n.get( "mirrors.delete_button" ),
      on: { click: () => this.onDelete( user , mirror ) },
    } );
    return Dom.el( "div" , { class: "d-flex flex-wrap align-items-start justify-content-between gap-2 border rounded p-3" , children: [
      Dom.el( "div" , { children: body } ),
      Dom.rowActions( this.direction( user , mirror ) , [ sync , remove ] ),
    ] } );
  },

  // Deleting asks whether to take the copies the mirror made away too.
  async onDelete( user , mirror ) {
    const result = await Dom.form( {
      title: I18n.get( "mirrors.delete_heading" ),
      submit: I18n.get( "mirrors.delete_submit" ),
      fields: [
        { name: "remove" , type: "checkbox" , label: I18n.get( "mirrors.remove_copies_label" ) , value: false , help: I18n.get( "mirrors.delete_help" ) },
      ],
      save: ( values ) => Api.deleteMirror( mirror.id , values.remove ),
    } );
    if ( !result ) return;
    const removed = result.removed || 0;
    Dom.toast( removed > 0 ? I18n.get( "mirrors.deleted_removed_toast" ).replace( "{count}" , String( removed ) ) : I18n.get( "mirrors.deleted_toast" ) , "ok" );
    await this.draw( user );
  },

  async onCreate( user ) {
    const others = Object.entries( this.names )
      .filter( ( entry ) => Number( entry[ 0 ] ) !== user.id && this.mirrorable[ entry[ 0 ] ] )
      .map( ( entry ) => ( { value: entry[ 0 ] , label: entry[ 1 ] } ) );
    const made = await Dom.form( {
      title: I18n.get( "mirrors.create_heading" ),
      submit: I18n.get( "mirrors.create_submit" ),
      fields: [
        { name: "other" , type: "select" , label: I18n.get( "mirrors.other_label" ) , options: others , required: true },
        { name: "direction" , type: "select" , label: I18n.get( "mirrors.direction_label" ) , value: "to" , options: [
          { value: "to" , label: I18n.get( "mirrors.direction_to_option" ) },
          { value: "from" , label: I18n.get( "mirrors.direction_from_option" ) },
        ] },
        { name: "two_way" , type: "checkbox" , label: I18n.get( "mirrors.two_way_label" ) , value: false },
        { name: "clash" , type: "select" , label: I18n.get( "mirrors.clash_label" ) , value: "suffix" , options: [
          { value: "suffix" , label: I18n.get( "mirrors.clash_suffix_option" ) },
          { value: "skip" , label: I18n.get( "mirrors.clash_skip_option" ) },
        ] },
      ],
      save: ( values ) => {
        const other = Number( values.other );
        const from = values.direction === "to" ? user.id : other;
        const to = values.direction === "to" ? other : user.id;
        return Api.createMirror( from , to , values.two_way , values.clash );
      },
    } );
    if ( !made ) return;
    Dom.toast( I18n.get( "mirrors.created_toast" ) , "ok" );
    await this.draw( user );
  },
};
