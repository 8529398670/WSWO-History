// The Instances screen (spec 14-instances.md), and the owner's way in and out
// of instances. app.js calls Instances.init( me ) for everyone.
//
// The screen is the owner's control session's alone: the server answers
// anyone else, the owner's seat in an instance included, with a 404, so
// nothing inside an instance learns another exists. In an instance the owner
// gets one thing here instead: the sidebar's way back to this screen.
//
// Moving between the two is a hand-off: the server makes a one-use link that
// lives a minute, and the page follows it at once, which ends the session it
// left.
const Instances = {
  me: null,

  async init( me ) {
    this.me = me;
    if ( me.kind === "owner" && me.scope !== "c" ) this.offerWayBack();
    if ( !me.is_owner || me.scope !== "c" ) return;
    Dom.show( Dom.get( "instances-panel" ) , true );
    Dom.onSubmit( Dom.get( "create-instance-form" ) , ( event ) => this.onCreate( event ) );
    Dom.get( "instance-link-copy" ).addEventListener( "click" , () => Dom.copy( Dom.get( "instance-link-value" ) ) );
    Dom.onPress( Dom.get( "legacy-end-button" ) , () => this.onEndLegacy() );
    window.addEventListener( "nav" , () => {
      if ( Nav.current() === "instances" ) this.refresh();
    } );
    await this.refresh();
  },

  // The seat's sidebar button back to the Instances screen.
  offerWayBack() {
    const button = Dom.get( "back-to-control" );
    Dom.show( button , true );
    Dom.onPress( button , () => this.handOff( Api.backToControl() ) );
  },

  // Follows a hand-off link: it is spent by this POST, as a login link is.
  async handOff( asked ) {
    try {
      const link = await asked;
      const result = await Api.login( link.login_path.replace( /^\/login\// , "" ) );
      if ( result.two_factor ) {
        TwoFactor.ask( result.challenge );
        return;
      }
      window.location.replace( "/" );
    } catch ( error ) {
      App.showError( error.message );
    }
  },

  async refresh() {
    let listing;
    let storage = { instances: [] };
    try {
      listing = await Api.instances();
      storage = await Api.ownerStorage();
    } catch ( error ) {
      if ( !listing ) {
        App.showError( error.message );
        return;
      }
    }
    const bytes = new Map( storage.instances.map( ( row ) => [ row.iid , row.bytes ] ) );
    const disk = storage.disk_total_bytes ? I18n.get( "instances.disk_line" )
      .replace( "{free}" , Dom.size( storage.disk_free_bytes ) )
      .replace( "{total}" , Dom.size( storage.disk_total_bytes ) ) : "";
    Dom.text( Dom.get( "instances-disk" ) , disk );
    Dom.show( Dom.get( "instances-disk" ) , disk !== "" );
    Dom.show( Dom.get( "legacy-box" ) , listing.legacy_credentials );
    const used = listing.legacy_used_30d || 0;
    Dom.text( Dom.get( "legacy-used" ) , used === 0 ? I18n.get( "instances.legacy_used_none" ) : I18n.get( "instances.legacy_used" ).replace( "{count}" , String( used ) ) );

    const body = Dom.get( "instances-table" ).querySelector( "tbody" );
    Dom.swap( body , ...listing.instances.map( ( instance ) => Dom.el( "tr" , { attrs: { "data-key": "instance-" + instance.iid } , children: [
      Dom.el( "td" , { children: [
        Dom.el( "div" , { text: instance.name } ),
        Dom.el( "div" , { class: "small text-body-secondary font-monospace" , text: instance.iid } ),
      ] } ),
      Dom.el( "td" , { children: [ this.status( instance ) ] } ),
      Dom.el( "td" , { text: instance.accounts === null ? "" : String( instance.accounts ) } ),
      Dom.el( "td" , { class: "text-nowrap" , text: bytes.has( instance.iid ) ? Dom.size( bytes.get( instance.iid ) ) : "" } ),
      Dom.el( "td" , { class: "text-nowrap" , children: [ Dom.when( instance.created_at ) ] } ),
      Dom.el( "td" , { children: [ Dom.rowActions( instance.name , this.actions( instance ) ) ] } ),
    ] } ) ) );
    if ( listing.instances.length === 0 ) Pager.empty( Dom.get( "instances-table" ) );
    Pager.label( "instances-table" );
  },

  status( instance ) {
    const tone = { active: "success" , archived: "secondary" , offline: "warning" }[ instance.status ] || "secondary";
    return Dom.badge( I18n.get( "instances.status_" + instance.status ) || instance.status , tone );
  },

  button( key , run , danger ) {
    return Dom.el( "button" , {
      class: "btn btn-sm " + ( danger ? "btn-outline-danger" : "btn-outline-secondary" ),
      text: I18n.get( key ),
      on: { click: async () => {
        try {
          await run();
        } catch ( error ) { App.showError( error.message ); }
      } },
    } );
  },

  actions( instance ) {
    const active = instance.status === "active";
    return [
      active ? this.button( "instances.enter_button" , () => this.handOff( Api.enterInstance( instance.iid ) ) ) : null,
      active ? this.button( "instances.admins_button" , () => this.onAdmins( instance ) ) : null,
      this.button( "instances.rename_button" , () => this.onRename( instance ) ),
      this.button( "instances.limits_button" , () => this.onLimits( instance ) ),
      this.button( "instances.sign_in_button" , () => this.onOverrides( instance ) ),
      this.button( "instances.export_button" , () => this.onExport( instance ) ),
      active ? this.button( "instances.archive_button" , () => this.onArchive( instance ) , true ) : null,
      instance.status === "archived" ? this.button( "instances.restore_button" , () => this.onRestore( instance ) ) : null,
    ];
  },

  async onCreate( event ) {
    event.preventDefault();
    const name = Dom.get( "new-instance-name" ).value.trim();
    const adminName = Dom.get( "new-instance-admin" ).value.trim();
    let made;
    try {
      made = await Api.createInstance( name , adminName );
    } catch ( error ) {
      App.showError( error.message );
      return;
    }
    event.target.reset();
    Dom.text( Dom.get( "instance-link-value" ) , window.location.origin + made.login_path );
    Dom.text( Dom.get( "instance-link-notice" ) , I18n.get( "instances.created_notice" ).replace( "{name}" , () => name ) );
    Dom.show( Dom.get( "instance-link-box" ) , true );
    await this.refresh();
  },

  async onRename( instance ) {
    const saved = await Dom.form( {
      title: I18n.get( "instances.rename_heading" ),
      fields: [ { name: "name" , label: I18n.get( "instances.name_label" ) , value: instance.name , required: true , maxLength: 80 } ],
      save: ( values ) => Api.renameInstance( instance.iid , values.name.trim() ),
    } );
    if ( saved ) await this.refresh();
  },

  // Limits in the units people think in; 0 or blank is the container's
  // default.
  async onLimits( instance ) {
    const limits = instance.limits || {};
    const saved = await Dom.form( {
      title: I18n.get( "instances.limits_heading" ).replace( "{name}" , () => instance.name ),
      fields: [
        { name: "accounts" , label: I18n.get( "instances.max_accounts_label" ) , type: "number" , min: 0 , value: limits.max_accounts || 0 , help: I18n.get( "instances.default_help" ) },
        { name: "storage" , label: I18n.get( "instances.storage_mb_label" ) , type: "number" , min: 0 , value: Math.round( ( limits.storage_bytes || 0 ) / ( 1 << 20 ) ) , help: I18n.get( "instances.default_help" ) },
        { name: "requests" , label: I18n.get( "instances.requests_label" ) , type: "number" , min: 0 , value: limits.requests_per_minute || 0 , help: I18n.get( "instances.default_help" ) },
      ],
      save: ( values ) => Api.setInstanceLimits( instance.iid , {
        max_accounts: values.accounts || 0,
        storage_bytes: ( values.storage || 0 ) * ( 1 << 20 ),
        requests_per_minute: values.requests || 0,
      } ),
    } );
    if ( saved ) await this.refresh();
  },

  // Each switch only turns something off: none can loosen config.yaml.
  async onOverrides( instance ) {
    const overrides = instance.auth_overrides || {};
    const saved = await Dom.form( {
      title: I18n.get( "instances.sign_in_heading" ).replace( "{name}" , () => instance.name ),
      fields: [
        { name: "passwords_off" , label: I18n.get( "instances.passwords_off_label" ) , type: "checkbox" , value: Boolean( overrides.passwords_off ) },
        { name: "invite_links_off" , label: I18n.get( "instances.invite_links_off_label" ) , type: "checkbox" , value: Boolean( overrides.invite_links_off ) },
        { name: "api_keys_off" , label: I18n.get( "instances.api_keys_off_label" ) , type: "checkbox" , value: Boolean( overrides.api_keys_off ) },
      ],
      save: ( values ) => Api.setInstanceOverrides( instance.iid , values ),
    } );
    if ( saved ) await this.refresh();
  },

  // Who runs the instance: ticked accounts are its instance admins.
  async onAdmins( instance ) {
    const listing = await Api.instanceAccounts( instance.iid );
    const people = listing.users.filter( ( user ) => user.kind !== "service" );
    const current = people.filter( ( user ) => user.role === "instance_admin" ).map( ( user ) => String( user.id ) );
    const saved = await Dom.form( {
      title: I18n.get( "instances.admins_heading" ).replace( "{name}" , () => instance.name ),
      fields: [ {
        name: "admins",
        label: I18n.get( "instances.admins_label" ),
        type: "checks",
        options: people.map( ( user ) => ( { value: String( user.id ) , label: user.display_name } ) ),
        value: current,
        help: I18n.get( "instances.admins_help" ),
      } ],
      save: async ( values ) => {
        const ticked = new Set( values.admins );
        for ( const user of people ) {
          const was = current.includes( String( user.id ) );
          const now = ticked.has( String( user.id ) );
          if ( was !== now ) await Api.setInstanceAdmin( instance.iid , user.id , now );
        }
      },
    } );
    if ( saved ) Dom.toast( I18n.get( "ui.saved" ) , "ok" );
  },

  async onArchive( instance ) {
    if ( !( await Dom.confirm( I18n.get( "instances.archive_confirm" ).replace( "{name}" , () => instance.name ) ) ) ) return;
    await Api.archiveInstance( instance.iid );
    await this.refresh();
  },

  async onRestore( instance ) {
    await Api.restoreInstance( instance.iid );
    await this.refresh();
  },

  // The file holds every account and file of the instance: with its key in,
  // it opens anywhere, so that is asked for on purpose.
  async onExport( instance ) {
    const chosen = await Dom.form( {
      title: I18n.get( "instances.export_heading" ).replace( "{name}" , () => instance.name ),
      submit: I18n.get( "instances.export_button" ),
      fields: [ { name: "include_key" , label: I18n.get( "instances.include_key_label" ) , type: "checkbox" , value: false , help: I18n.get( "instances.include_key_help" ) } ],
      save: ( values ) => values,
    } );
    if ( !chosen ) return;
    const archive = await Api.exportInstance( instance.iid , chosen.include_key );
    const url = URL.createObjectURL( archive );
    const link = Dom.el( "a" , { attrs: { href: url , download: "instance-" + instance.iid + ".tar.gz" } } );
    document.body.appendChild( link );
    link.click();
    link.remove();
    URL.revokeObjectURL( url );
  },

  async onEndLegacy() {
    if ( !( await Dom.confirm( I18n.get( "instances.legacy_end_confirm" ) ) ) ) return;
    try {
      await Api.endLegacyCredentials();
      await this.refresh();
    } catch ( error ) { App.showError( error.message ); }
  },
};
