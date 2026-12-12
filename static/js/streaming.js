// The Streaming services screen (the owner, or an instance admin, inside an
// instance: each instance has its own keys): the keys and tokens the app uses
// to match tracks to Apple Music, Spotify and YouTube, and to create playlists.
// app.js calls Streaming.init( me ); only they get past the first line, and
// the server answers anyone else's call with a 404 regardless.
//
// A value goes in and never comes back. The server says only which fields are
// set, so a field is never prefilled: the box is empty, the badge says Set or
// Not set, and Save replaces what is stored while Clear removes it. Beside the
// fields each card says what the service can do now and how far matching has
// got, from the same status the History screen reads.
const Streaming = {
  order: [ "apple" , "spotify" , "youtube" ],
  // The card of each service as drawn: the parts that change in place.
  cards: new Map(),

  async init( me ) {
    // The archive and its keys are each instance's own: control has none.
    // A view link or a viewer only looks, so neither gets the keys screen.
    const runsInstance = ( me.is_owner || me.account_role === "instance_admin" ) && me.role !== "viewer" && !me.viewing;
    if ( !runsInstance || me.scope === "c" ) return;
    Dom.show( Dom.get( "streaming-panel" ) , true );
    window.addEventListener( "nav" , () => {
      if ( Nav.current() === "streaming" ) this.refresh();
    } );
    await this.refresh();
  },

  // Both calls, side by side: the owner's route says which fields are set, and
  // the status adds how matching is going (resolved, pending, today's searches).
  async refresh() {
    let owner;
    let status;
    try {
      [ owner , status ] = await Promise.all( [ Api.streaming() , Api.historyStatus() ] );
    } catch ( error ) {
      App.showError( I18n.get( "streaming.load_failed" ) + " " + error.message );
      return;
    }
    this.paint( owner.services , status.services || {} );
  },

  paint( fields , status ) {
    if ( this.cards.size === 0 ) {
      Dom.swap( Dom.get( "streaming-cards" ) , ...this.order.filter( ( key ) => fields[ key ] ).map( ( key ) => this.build( key , fields[ key ] ) ) );
    }
    this.order.forEach( ( key ) => {
      if ( fields[ key ] ) this.update( key , fields[ key ] , status[ key ] || {} );
    } );
  },

  // A card's structure, built once so that what is typed in one field survives
  // a change to another.
  build( key , state ) {
    const card = { fields: new Map() };
    card.resolve = Dom.el( "span" , { class: "badge" } );
    card.create = Dom.el( "span" , { class: "badge" } );
    card.lines = Dom.el( "div" , { class: "small text-body-secondary mb-3" } );
    const fieldForms = Object.keys( state.fields ).map( ( name ) => this.field( key , name , card ) );
    this.cards.set( key , card );
    return Dom.el( "section" , { class: "card" , attrs: { id: "streaming-" + key } , children: [
      Dom.el( "div" , { class: "card-body" , children: [
        Dom.el( "h3" , { class: "card-title" , text: state.label || I18n.get( "services." + key ) } ),
        Dom.el( "div" , { class: "d-flex flex-wrap gap-2 mb-2" , children: [ card.resolve , card.create ] } ),
        card.lines,
        Dom.el( "p" , { class: "text-body-secondary" , text: I18n.get( "streaming.help_" + key ) } ),
        ...fieldForms,
      ] } ),
    ] } );
  },

  // One field: its name and Set / Not set badge, a box for a new value, Save
  // and Clear.
  field( service , name , card ) {
    const id = "streaming-" + service + "-" + name.replace( /_/g , "-" );
    const label = I18n.get( "streaming.field_" + name ) || name;
    const badge = Dom.el( "span" , { class: "badge ms-2" } );
    const input = Dom.el( "input" , { class: "form-control" , attrs: {
      id: id , type: "password" , name: name , autocomplete: "new-password" , autocapitalize: "none" , spellcheck: "false" , maxlength: "4096" ,
    } } );
    const clear = Dom.el( "button" , {
      class: "btn btn-outline-danger",
      text: I18n.get( "streaming.clear_button" ),
      attrs: { type: "button" , "data-key": id + "-clear" },
      on: { click: () => this.onClear( service , name , label , input ) },
    } );
    const save = Dom.el( "button" , { class: "btn btn-primary" , text: I18n.get( "streaming.save_button" ) , attrs: { type: "submit" } } );
    const form = Dom.el( "form" , { class: "row g-2 align-items-end mb-3" , attrs: { autocomplete: "off" } , children: [
      Dom.el( "div" , { class: "col-md-8 col-xl-6" , children: [
        Dom.el( "label" , { class: "form-label" , attrs: { for: id } , children: [ Dom.el( "span" , { text: label } ) , badge ] } ),
        input,
      ] } ),
      Dom.el( "div" , { class: "col-md-auto d-flex flex-wrap gap-2" , children: [ save , clear ] } ),
    ] } );
    Dom.onSubmit( form , ( event ) => this.onSave( event , service , name , label , input ) );
    card.fields.set( name , { badge: badge , clear: clear } );
    return form;
  },

  // Brings a card up to date in place: the badges, the lines under the heading,
  // and which Clear buttons have anything to clear.
  update( key , state , status ) {
    const card = this.cards.get( key );
    const badge = ( node , on , yes , no ) => {
      node.className = "badge " + ( on ? "text-bg-success" : "text-bg-secondary" );
      node.textContent = I18n.get( on ? yes : no );
    };
    badge( card.resolve , state.canResolve , "streaming.can_resolve_yes" , "streaming.can_resolve_no" );
    badge( card.create , state.canCreate , "streaming.can_create_yes" , "streaming.can_create_no" );

    const names = ( list ) => ( list || [] ).map( ( name ) => I18n.get( "streaming.field_" + name ) || name ).join( ", " );
    const lines = [];
    if ( ( state.missingForResolve || [] ).length > 0 ) lines.push( I18n.fill( "streaming.missing_resolve" , { fields: names( state.missingForResolve ) } ) );
    if ( ( state.missingForCreate || [] ).length > 0 ) lines.push( I18n.fill( "streaming.missing_create" , { fields: names( state.missingForCreate ) } ) );
    if ( status.resolved !== undefined ) {
      lines.push( I18n.fill( "streaming.progress" , {
        resolved: this.num( status.resolved ) , notFound: this.num( status.notFound ) , pending: this.num( status.pending ) ,
      } ) );
    }
    const cap = status.dailySearchCap !== undefined ? status.dailySearchCap : state.dailySearchCap;
    if ( cap !== null && cap !== undefined ) {
      lines.push( I18n.fill( "streaming.budget" , { spent: this.num( status.spentToday || 0 ) , cap: this.num( cap ) } ) );
    }
    if ( status.note ) lines.push( String( status.note ) );
    if ( status.error ) lines.push( I18n.fill( "streaming.last_error" , { error: status.error } ) );
    Dom.swap( card.lines , ...lines.map( ( line ) => Dom.el( "p" , { class: "mb-1" , text: line } ) ) );

    Object.entries( state.fields ).forEach( ( entry ) => {
      const field = card.fields.get( entry[ 0 ] );
      if ( !field ) return;
      badge( field.badge , entry[ 1 ] , "streaming.status_set" , "streaming.status_unset" );
      field.clear.disabled = !entry[ 1 ];
    } );
  },

  num( value ) {
    return ( value || 0 ).toLocaleString( "en-US" );
  },

  // Saves what was typed into one field and leaves the others alone.
  async onSave( event , service , name , label , input ) {
    event.preventDefault();
    Dom.clearFieldError( input );
    const value = input.value.trim();
    if ( value === "" ) {
      Dom.toast( I18n.get( "ui.unchanged" ) , "ok" );
      return;
    }
    try {
      await Api.saveStreaming( service , { [ name ]: value } );
    } catch ( error ) {
      Dom.fieldError( input , Dom.worded( error ) );
      return;
    }
    // The value has gone to the server; it does not stay in the page.
    input.value = "";
    await this.refresh();
    Dom.toast( I18n.get( "streaming.saved" ) , "ok" );
  },

  // Removes a stored value. Asks first, since there is nothing to restore it
  // from (the value is never shown again).
  async onClear( service , name , label , input ) {
    const question = I18n.fill( "streaming.clear_confirm" , { field: label.toLowerCase() , service: I18n.get( "services." + service ) } );
    if ( !await Dom.confirm( question ) ) return;
    try {
      await Api.saveStreaming( service , { [ name ]: "" } );
    } catch ( error ) {
      Dom.fieldError( input , Dom.worded( error ) );
      return;
    }
    input.value = "";
    await this.refresh();
    Dom.toast( I18n.get( "streaming.cleared" ) , "ok" );
  },
};
