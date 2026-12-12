// View links: an account shown read-only to whoever holds the link, with no
// sign-in. Two cards share this file: "View links" on the Account screen (the
// person's own links) and the same card under the Users table, from a row's
// View links button, for an admin looking at another account. Both are drawn
// into a mount element by draw(); only the Api calls differ. app.js calls
// ViewLinks.init( me ) once it knows who is signed in.
//
// The link itself is shown once, when it is made, as a login link is: the
// server keeps only a hash. The server checks every limit again.
const ViewLinks = {
  // Whose links an admin has open under the Users table.
  shownFor: null,
  // Minutes; "" is the server's default (7 days), 0 never.
  EXPIRES: [
    [ "" , "expires_default" ],
    [ "60" , "expires_1h" ],
    [ "1440" , "expires_1d" ],
    [ "43200" , "expires_30d" ],
    [ "0" , "expires_never" ],
  ],

  // The calls for your own links, and for another account's.
  own() {
    return {
      list: () => Api.viewLinks(),
      create: ( options ) => Api.createViewLink( options ),
      revoke: ( linkId ) => Api.revokeViewLink( linkId ),
    };
  },

  forUser( user ) {
    return {
      list: () => Api.userViewLinks( user.id ),
      create: ( options ) => Api.createUserViewLink( user.id , options ),
      revoke: ( linkId ) => Api.revokeUserViewLink( user.id , linkId ),
    };
  },

  async init( me ) {
    // Someone looking through a view link, a viewer, or the owner's seat in
    // an instance (which has no links of its own) makes none.
    if ( me.viewing || me.role === "viewer" || App.isSeat( me ) ) return;
    Dom.show( Dom.get( "view-links-card" ) , true );
    const calls = this.own();
    const mount = Dom.get( "view-links-body" );
    const redraw = () => this.draw( mount , calls , null );
    window.addEventListener( "nav" , () => {
      if ( Nav.current() === "account" ) redraw();
    } );
    await redraw();
  },

  // An admin's card for one account, under the Users table.
  async showFor( user ) {
    if ( !this.shownFor || this.shownFor.id !== user.id ) Dom.clear( Dom.get( "user-view-links-body" ) );
    this.shownFor = user;
    Dom.text( Dom.get( "user-view-links-heading" ) , I18n.get( "view_links.user_heading" ).replace( "{name}" , () => user.display_name ) );
    Dom.show( Dom.get( "user-view-links" ) , true );
    await this.draw( Dom.get( "user-view-links-body" ) , this.forUser( user ) , user );
    Dom.reveal( Dom.get( "user-view-links" ) );
  },

  closeFor() {
    this.shownFor = null;
    Dom.clear( Dom.get( "user-view-links-body" ) );
    Dom.show( Dom.get( "user-view-links" ) , false );
  },

  // The request body for what the form answered. Defaults are left out, so
  // the server's apply.
  body( values ) {
    const body = {};
    if ( values.label ) body.label = values.label;
    if ( values.uses != null ) body.max_uses = values.uses;
    if ( values.expires !== "" ) body.expires_in_minutes = Number( values.expires );
    if ( values.show_banner ) body.show_banner = true;
    if ( values.auto_open ) body.auto_open = true;
    return body;
  },

  fields() {
    return [
      { name: "label" , label: I18n.get( "view_links.label_label" ) , maxLength: 80 , help: I18n.get( "view_links.label_help" ) },
      { name: "uses" , type: "number" , label: I18n.get( "view_links.uses_label" ) , min: 1 , max: 1000 , help: I18n.get( "view_links.uses_help" ) },
      { name: "expires" , type: "select" , label: I18n.get( "view_links.expires_label" ) , value: "" ,
        options: this.EXPIRES.map( ( [ value , key ] ) => ( { value: value , label: I18n.get( "view_links." + key ) } ) ),
        help: I18n.get( "view_links.expires_help" ) },
      { name: "show_banner" , type: "checkbox" , label: I18n.get( "view_links.show_banner_label" ) , value: false , help: I18n.get( "view_links.show_banner_help" ) },
      { name: "auto_open" , type: "checkbox" , label: I18n.get( "view_links.auto_open_label" ) , value: false , help: I18n.get( "view_links.auto_open_help" ) },
    ];
  },

  expiry( link ) {
    if ( !link.expires_at ) return I18n.get( "view_links.never_expires" );
    return new Date( link.expires_at ).toLocaleString( undefined , { dateStyle: "medium" , timeStyle: "short" } );
  },

  uses( link ) {
    const key = link.max_uses > 0 ? "view_links.uses_of" : "view_links.uses_no_limit";
    return I18n.get( key ).replace( "{used}" , String( link.uses ) ).replace( "{max}" , String( link.max_uses ) );
  },

  // Small notes beside the label for the link's two choices.
  options( link ) {
    const notes = [];
    if ( link.show_banner ) notes.push( "view_links.option_banner" );
    if ( link.auto_open ) notes.push( "view_links.option_auto_open" );
    return notes.map( ( key ) => Dom.el( "span" , { class: "badge text-bg-light border ms-2 fw-normal" , text: I18n.get( key ) } ) );
  },

  status( link ) {
    if ( link.live ) return Dom.badge( I18n.get( "view_links.status_live" ) , "success" );
    if ( link.revoked_at ) return Dom.badge( I18n.get( "view_links.status_revoked" ) , "secondary" );
    return Dom.badge( I18n.get( "view_links.status_ended" ) , "warning" );
  },

  // Fills mount with the link-making button, the box a made link shows in,
  // and the list. user is null for your own links.
  async draw( mount , calls , user ) {
    let links = [];
    try {
      links = ( await calls.list() ).links || [];
    } catch ( error ) {
      App.showError( error.message );
      return;
    }
    // Where a link just made is shown, between the button and the list.
    const slot = Dom.el( "div" , { attrs: { "data-made-link": "" } } );
    const refresh = () => this.draw( mount , calls , user );
    const make = Dom.el( "button" , {
      class: "btn btn-outline-secondary",
      text: I18n.get( "view_links.make_button" ),
      on: { click: async () => {
        const made = await Dom.form( {
          title: I18n.get( "view_links.make_heading" ),
          submit: I18n.get( "view_links.make_submit" ),
          fields: this.fields(),
          save: ( values ) => calls.create( this.body( values ) ),
        } );
        if ( !made ) return;
        await refresh();
        this.showMade( mount , made );
      } },
    } );
    const rows = links.map( ( link ) => this.row( link , async () => {
      await calls.revoke( link.id );
      Dom.toast( I18n.get( "view_links.revoked_toast" ) , "ok" );
      await refresh();
    } ) );
    const table = Dom.el( "table" , { class: "table table-hover align-middle mt-3 mb-0" , children: [
      Dom.el( "thead" , { children: [ Dom.el( "tr" , { children: [
        "table_label" , "table_uses" , "table_expires" , "table_status" , "table_last_used" , "table_actions",
      ].map( ( key ) => Dom.el( "th" , { text: I18n.get( "view_links." + key ) , attrs: { scope: "col" } } ) ) } ) ] } ),
      Dom.el( "tbody" , { children: rows } ),
    ] } );
    const list = links.length === 0
      ? Dom.el( "p" , { class: "text-body-secondary mt-3 mb-0" , text: I18n.get( "view_links.empty" ) } )
      : Dom.el( "div" , { class: "table-responsive" , children: [ table ] } );
    const children = [ make , slot , list ];
    if ( user === null ) children.unshift( Dom.el( "p" , { class: "text-body-secondary" , text: I18n.get( "view_links.description" ) } ) );
    mount.replaceChildren( ...children );
  },

  // The link just made, with its full address and a copy button. Shown once.
  showMade( mount , made ) {
    const value = Dom.el( "code" , { text: window.location.origin + made.view_path } );
    const box = Dom.el( "div" , { class: "alert alert-info alert-dismissible mt-3 mb-0" , children: [
      Dom.el( "button" , { class: "btn-close" , attrs: { type: "button" , "data-box-close": "" , "aria-label": I18n.get( "nav.close" ) } } ),
      Dom.el( "p" , { class: "mb-2" , text: I18n.get( "view_links.link_notice" ) } ),
      Dom.el( "div" , { class: "link-box" , children: [
        value,
        Dom.el( "button" , { class: "btn btn-sm btn-outline-secondary" , text: I18n.get( "view_links.copy_button" ) , on: { click: () => Dom.copy( value ) } } ),
      ] } ),
    ] } );
    mount.querySelector( "[data-made-link]" ).replaceChildren( box );
    Dom.reveal( box );
  },

  row( link , revoke ) {
    const name = link.label || I18n.get( "view_links.no_label" );
    const revokeButton = !link.live ? null : Dom.el( "button" , {
      class: "btn btn-sm btn-outline-danger text-nowrap",
      text: I18n.get( "view_links.revoke_button" ),
      on: { click: async () => {
        if ( !( await Dom.confirm( I18n.get( "view_links.revoke_confirm" ) ) ) ) return;
        try {
          await revoke();
        } catch ( error ) { App.showError( error.message ); }
      } },
    } );
    return Dom.el( "tr" , { children: [
      Dom.el( "td" , { children: [
        Dom.el( "span" , { class: link.label ? "" : "text-body-secondary" , text: name } ),
        ...this.options( link ),
      ] } ),
      Dom.el( "td" , { class: "text-nowrap" , text: this.uses( link ) } ),
      Dom.el( "td" , { class: "text-nowrap" , text: this.expiry( link ) } ),
      Dom.el( "td" , { children: [ this.status( link ) ] } ),
      Dom.el( "td" , { class: "text-nowrap" , children: [ Dom.when( link.last_used_at , I18n.get( "view_links.never_used" ) ) ] } ),
      Dom.el( "td" , { children: revokeButton ? [ Dom.rowActions( name , [ revokeButton ] ) ] : [] } ),
    ] } );
  },
};
