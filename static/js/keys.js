// API keys: what has standing, non-browser access to this app. Your own are a
// card on the Account screen; an admin's view of every key is its own screen.
//
// Its own file with its own init(), per the convention in the frontend
// reference -- app.js stays the account/admin screen rather than growing a
// second one. app.js calls Keys.init( me ) once it knows who is signed in.
//
// Two places, and the difference matters: "my keys" is for every signed-in
// user, and the all-keys table is the admin's answer to "who and what can get
// in". A key created here carries a role from the same set users have, and can
// never be given more than the account that owns it.
//
// An admin can also make a key that acts as someone else, on the all-keys
// screen. The picker only offers the accounts the server would allow, and the
// key says who made it in both tables, so the person it acts as can see that.
const Keys = {
  me: null,
  // The accounts in the picker, by id, for the role choice to look at.
  targets: new Map(),

  async init( me ) {
    this.me = me;
    // The server can switch the whole feature off (auth.api_keys: false in config.yaml). When it
    // has, the endpoints are gone, so showing the panel would only produce a
    // form that 404s.
    if ( me.api_keys_enabled === false ) return;

    Dom.show( Dom.get( "api-keys-panel" ) , true );
    // What a key can call: api.json in app.repo, else the server's own.
    if ( me.openapi_url ) {
      Dom.get( "key-spec-link" ).setAttribute( "href" , me.openapi_url );
      Dom.show( Dom.get( "key-spec-line" ) , true );
      // The same reference written for people, config/api.md: where the
      // repository's site renders it when app.repo is set, else this
      // server's own /docs/api page.
      if ( me.api_doc_url ) {
        Dom.get( "key-doc-link" ).setAttribute( "href" , me.api_doc_url );
        Dom.show( Dom.get( "key-doc-part" ) , true );
      }
    }
    // The role choice: user or viewer for everyone, admin only for an admin.
    // An "admin" entry the server would refuse is worse than no entry at all.
    Dom.show( Dom.get( "key-role-field" ) , me.role !== "viewer" );
    const adminOption = Dom.get( "key-role" ).querySelector( "option[value=admin]" );
    adminOption.disabled = !App.isAdmin( me );
    Dom.show( adminOption , App.isAdmin( me ) );
    Dom.onSubmit( Dom.get( "create-key-form" ) , this.onCreate.bind( this ) );
    Dom.get( "copy-key-button" ).addEventListener( "click" , this.onCopy.bind( this ) );
    Pager.sortable( "keys-table" , () => this.refresh() );
    Pager.search( "keys-table" , "keys-search" , () => this.refresh() );
    Pager.filter( "keys-table" , "keys-live-only" , { live: true } , () => this.refresh() );
    await this.refresh();

    if ( !App.isAdmin( me ) || me.scope === "c" ) return;
    Dom.show( Dom.get( "admin-keys-panel" ) , true );
    Dom.onSubmit( Dom.get( "create-user-key-form" ) , this.onCreateFor.bind( this ) );
    Dom.get( "user-key-user" ).addEventListener( "change" , this.onTargetChange.bind( this ) );
    Dom.get( "copy-user-key-button" ).addEventListener( "click" , () => Dom.copy( Dom.get( "user-key-secret-value" ) ) );
    Pager.sortable( "admin-keys-table" , () => this.refreshAll() );
    Pager.search( "admin-keys-table" , "admin-keys-search" , () => this.refreshAll() );
    Pager.filter( "admin-keys-table" , "admin-keys-live-only" , { live: true } , () => this.refreshAll() );
    await this.refreshAll();
  },

  // A key is shown once, on creation, and is unrecoverable afterwards -- the
  // server stores only a hash. Saying so next to the value is the whole reason
  // this box exists rather than a toast that disappears.
  showSecret( credential ) {
    Dom.text( Dom.get( "key-secret-value" ) , credential );
    Dom.show( Dom.get( "key-secret-box" ) , true );
  },

  async onCopy() {
    await Dom.copy( Dom.get( "key-secret-value" ) );
  },

  async onCreate( event ) {
    event.preventDefault();
    const name = Dom.get( "key-name" ).value.trim();
    const role = Dom.get( "key-role" ).value;

    // An empty field means "no opinion", which the server reads as its
    // configured default. Sending 0 instead would ask for a key that never
    // expires, which is a different thing and has to be typed on purpose.
    const rawDays = Dom.get( "key-days" ).value.trim();
    const expiresInDays = rawDays === "" ? null : Number( rawDays );

    try {
      const created = await Api.createKey( name , role , expiresInDays );
      this.showSecret( created.credential );
      Dom.get( "key-name" ).value = "";
      Dom.get( "key-days" ).value = "";
      await this.refresh();
      if ( App.inInstanceAdmin() ) await this.refreshAll();
    } catch ( error ) {
      App.showError( error.message );
    }
  },

  // Who an admin may make a key for: the server's rules, so nobody is offered
  // a choice it would refuse. Admin accounts are the owner's to choose, nobody
  // picks the owner, and a disabled account cannot hold a new key.
  mayMintFor( user ) {
    if ( user.id === this.me.id || user.owner || user.disabled ) return false;
    return App.mayManage( user );
  },

  // Every page of accounts, since a picker missing someone looks like a bug.
  async loadTargets() {
    const users = [];
    let offset = 0;
    while ( offset !== null ) {
      const page = await Api.listUsers( offset );
      users.push( ...page.users );
      offset = page.next;
    }
    const picker = Dom.get( "user-key-user" );
    const chosen = picker.value;
    this.targets = new Map();
    picker.replaceChildren();
    for ( const user of users ) {
      if ( !this.mayMintFor( user ) ) continue;
      this.targets.set( String( user.id ) , user );
      picker.appendChild( Dom.el( "option" , { text: user.display_name , attrs: { value: String( user.id ) } } ) );
    }
    if ( this.targets.has( chosen ) ) picker.value = chosen;
    this.onTargetChange();
  },

  // A key never outranks its account (viewer < user < admin; an instance
  // admin's keys are admin keys at most), so only the
  // roles up to the account's own are offered.
  onTargetChange() {
    const target = this.targets.get( Dom.get( "user-key-user" ).value );
    const role = Dom.get( "user-key-role" );
    const rank = { viewer: 1 , user: 2 , admin: 3 , instance_admin: 3 };
    const ceiling = target === undefined ? 2 : rank[ target.role ] || 1;
    role.querySelectorAll( "option" ).forEach( ( option ) => { option.disabled = rank[ option.value ] > ceiling; } );
    if ( rank[ role.value ] > ceiling ) role.value = ceiling >= 2 ? "user" : "viewer";
  },

  async onCreateFor( event ) {
    event.preventDefault();
    const target = this.targets.get( Dom.get( "user-key-user" ).value );
    if ( target === undefined ) return;
    const rawDays = Dom.get( "user-key-days" ).value.trim();
    const expiresInDays = rawDays === "" ? null : Number( rawDays );
    try {
      const created = await Api.createKeyFor( target.id , Dom.get( "user-key-name" ).value.trim() , Dom.get( "user-key-role" ).value , expiresInDays );
      Dom.text( Dom.get( "user-key-secret-value" ) , created.credential );
      Dom.show( Dom.get( "user-key-secret-box" ) , true );
      Dom.get( "user-key-name" ).value = "";
      Dom.get( "user-key-days" ).value = "";
      await this.refreshAll();
    } catch ( error ) {
      App.showError( error.message );
    }
  },

  // The name cell: the name edits in place, and a key someone else made says so
  // under it. rename is the endpoint, as in revokeButton; refreshOther is the
  // table this one is not. This table keeps its row, so the name being edited
  // does not vanish from under the keyboard; the other shows the same key.
  nameCell( key , rename , refreshOther ) {
    // A viewer changes nothing, its own keys' names included.
    const plain = Keys.me.role === "viewer" ? Dom.el( "span" , { text: key.name } ) : null;
    const cell = Dom.el( "td" , { children: [ plain || Dom.editable( key.name , {
      label: I18n.get( "api_keys.table_name" ),
      maxLength: 80,
      save: async function ( name ) {
        const previous = key.name;
        await rename( key.id , name , previous );
        key.name = name;
        Undo.record( {
          label: I18n.get( "undo.rename_key" ),
          toast: true,
          undo: async () => { await rename( key.id , previous , name ); await Keys.refreshBoth(); },
          redo: async () => { await rename( key.id , name , previous ); await Keys.refreshBoth(); },
        } );
        refreshOther().catch( ( error ) => App.showError( error.message ) );
      },
    } ) ] } );
    cell.appendChild( Dom.el( "div" , {
      class: "small text-body-secondary",
      children: [ Dom.el( "span" , { text: I18n.get( "api_keys.created" ) + " " } ) , Dom.when( key.created_at ) ],
    } ) );
    if ( key.created_by ) {
      cell.appendChild( Dom.el( "div" , {
        class: "small text-body-secondary",
        text: I18n.get( "api_keys.created_by" ).replace( "{name}" , key.created_by_name || ( "#" + key.created_by ) ),
      } ) );
    }
    return cell;
  },

  statusText( key ) {
    if ( key.revoked ) return I18n.get( "api_keys.status_revoked" );
    if ( key.expired ) return I18n.get( "api_keys.status_expired" );
    return I18n.get( "api_keys.status_active" );
  },

  statusBadge( key ) {
    const tone = key.revoked ? "secondary" : key.expired ? "warning" : "success";
    return Dom.badge( Keys.statusText( key ) , tone );
  },

  // The status cell: the badge, and a second one while the key may make
  // sign-in links, so that stands out in both tables.
  statusCell( key ) {
    const badges = [ Keys.statusBadge( key ) ];
    if ( key.may_sign_in && key.live ) {
      badges.push( document.createTextNode( " " ) , Dom.badge( I18n.get( "api_keys.status_sign_in" ) , "warning" ) );
    }
    if ( key.may_mint_keys && key.live ) {
      badges.push( document.createTextNode( " " ) , Dom.badge( I18n.get( "api_keys.status_mint" ) , "danger" ) );
    }
    if ( key.agent_key ) {
      badges.push( document.createTextNode( " " ) , Dom.badge( I18n.get( "api_keys.status_agent" ) , "info" ) );
    }
    if ( key.minted_by_key ) {
      const text = I18n.get( key.agent_key ? "api_keys.agent_minted_by" : "api_keys.minted_by" ).replace( "{key}" , () => key.minted_by_key );
      badges.push( Dom.el( "div" , { class: "small text-body-secondary" , text } ) );
    }
    return Dom.el( "td" , { children: badges } );
  },

  // The switch for letting one of your own keys make a login link for your
  // account. Only on your own table: nobody else may flip it, not even an
  // admin. Turning it on asks first, since the key then is as good as a
  // browser session; turning it off does not, and voids any unused link the
  // key made. Either way it takes effect on the key's next request.
  signInButton( key ) {
    const text = I18n.get( key.may_sign_in ? "api_keys.sign_in_on_button" : "api_keys.sign_in_off_button" );
    if ( text === "" || ( !key.live && !key.may_sign_in ) ) return null;
    return Dom.el( "button" , {
      class: key.may_sign_in ? "btn btn-sm btn-warning" : "btn btn-sm btn-outline-secondary",
      text: text,
      attrs: { "aria-pressed": key.may_sign_in ? "true" : "false" },
      on: { click: async function () {
        const on = !key.may_sign_in;
        if ( on ) {
          const question = I18n.get( "api_keys.sign_in_confirm" );
          if ( question !== "" && !( await Dom.confirm( question ) ) ) return;
        }
        try {
          await Api.setKeySignIn( key.id , on );
          await Keys.refreshBoth();
        } catch ( error ) {
          App.showError( error.message );
          return;
        }
        Dom.toast( I18n.get( on ? "api_keys.sign_in_turned_on" : "api_keys.sign_in_turned_off" ) , "ok" );
      } },
    } );
  },

  // The owner's switch for letting one of the owner's own admin keys mint
  // keys for every other account: what an outside admin tool such as
  // ProjectPortal holds. Only on the owner's own table, on an admin key that
  // was not minted itself; turning it on asks first.
  mintButton( key ) {
    if ( !( Keys.me.is_owner || Keys.me.account_role === "instance_admin" ) || key.minted_by_key || key.role !== "admin" ) return null;
    if ( !key.live && !key.may_mint_keys ) return null;
    return Dom.el( "button" , {
      class: key.may_mint_keys ? "btn btn-sm btn-danger" : "btn btn-sm btn-outline-secondary",
      text: I18n.get( key.may_mint_keys ? "api_keys.mint_on_button" : "api_keys.mint_off_button" ),
      attrs: { "aria-pressed": key.may_mint_keys ? "true" : "false" },
      on: { click: async function () {
        const on = !key.may_mint_keys;
        if ( on && !( await Dom.confirm( I18n.get( "api_keys.mint_confirm" ) ) ) ) return;
        try {
          await Api.setKeyMintKeys( key.id , on );
          await Keys.refreshBoth();
        } catch ( error ) {
          App.showError( error.message );
          return;
        }
        Dom.toast( I18n.get( on ? "api_keys.mint_turned_on" : "api_keys.mint_turned_off" ) , "ok" );
      } },
    } );
  },

  // revokeButton and deleteButton are shared by both tables: the only
  // difference is which endpoint acts on the key, so that is the parameter.
  // Revoking keeps the row, marked dead; deleting takes it off the list.
  // Revoke is only offered on a live key, delete on every key.
  //
  // Delete is undoable and revoke is not. The server only marks a deleted
  // key, and can put it back for a few minutes, so delete asks nothing and
  // offers Undo instead. Revoking says "stop trusting this" -- the leaked-key
  // button -- and an undo would quietly trust it again, so it asks first and
  // stays done.
  revokeButton( key , revoke ) {
    if ( !key.live ) return null;
    return Dom.el( "button" , {
      class: "btn btn-sm btn-outline-danger",
      text: I18n.get( "api_keys.revoke_button" ),
      on: { click: async function () {
        // An empty confirm message means "do not ask", following the same
        // language.yaml rule as every other string here.
        const question = I18n.get( "api_keys.revoke_confirm" );
        if ( !( await Dom.confirm( question ) ) ) return;
        try {
          await revoke( key.id );
          await Keys.refresh();
          if ( App.inInstanceAdmin() ) await Keys.refreshAll();
        } catch ( error ) { App.showError( error.message ); }
      } },
    } );
  },

  // Changing when a key expires. Only on a live key, since the server will not
  // revive a dead one, and with no undo: it counts from today, so there is no
  // exact old date to go back to, and the dialog already asked.
  expiryButton( key , setExpiry ) {
    const text = I18n.get( "api_keys.expiry_button" );
    if ( !key.live || text === "" ) return null;
    return Dom.el( "button" , {
      class: "btn btn-sm btn-outline-secondary",
      text: text,
      on: { click: async function () {
        const saved = await Dom.form( {
          title: I18n.get( "api_keys.expiry_heading" ).replace( "{name}" , () => key.name ),
          fields: [ {
            name: "days",
            label: I18n.get( "api_keys.days_label" ),
            type: "number",
            min: 0,
            max: 3650,
            required: true,
            help: I18n.get( "api_keys.expiry_help" ),
          } ],
          save: ( values ) => setExpiry( key.id , values.days ),
        } );
        if ( saved === null ) return;
        try {
          await Keys.refreshBoth();
        } catch ( error ) { App.showError( error.message ); }
        Dom.toast( I18n.get( "api_keys.expiry_changed" ) , "ok" );
      } },
    } );
  },

  // Whether the server would let this admin change a key's expiry: their own, or
  // one they could have minted, which is the same rule. refreshAll loads the
  // accounts this looks at first.
  mayExtend( key ) {
    return key.user_id === this.me.id || this.targets.has( String( key.user_id ) );
  },

  deleteButton( key , remove , restore ) {
    return Dom.el( "button" , {
      class: "btn btn-sm btn-outline-danger",
      text: I18n.get( "api_keys.delete_button" ),
      on: { click: async function () {
        try {
          await remove( key.id );
          await Keys.refreshBoth();
        } catch ( error ) {
          App.showError( error.message );
          return;
        }
        Undo.record( {
          label: I18n.get( "undo.deleted_key" ),
          toast: true,
          undo: async () => { await restore( key.id ); await Keys.refreshBoth(); },
          redo: async () => { await remove( key.id ); await Keys.refreshBoth(); },
        } );
      } },
    } );
  },

  async refreshBoth() {
    await Keys.refresh();
    if ( App.inInstanceAdmin() ) await Keys.refreshAll();
  },

  async refresh() {
    const body = Dom.get( "keys-table" ).querySelector( "tbody" );
    await Pager.load( "keys-table" , "keys" , ( offset ) => Api.listKeys( offset , Pager.params( "keys-table" ) ) , function ( key ) {
      // createElement + textContent throughout: a key's name is free text its
      // owner typed. See the note at the top of dom.js.
      body.appendChild( Dom.el( "tr" , { children: [
        Keys.nameCell( key , ( id , name , expect ) => Api.renameKey( id , name , expect ) ,
          async () => { if ( App.inInstanceAdmin() ) await Keys.refreshAll(); } ),
        Dom.el( "td" , { text: key.role } ),
        Keys.statusCell( key ),
        Dom.el( "td" , { children: [ Dom.when( key.last_used_at , I18n.get( "api_keys.never" ) ) ] } ),
        Dom.el( "td" , { children: [ Dom.when( key.expires_at , I18n.get( "api_keys.never" ) ) ] } ),
        Dom.el( "td" , { children: [
          // A viewer's keys are listed, not changed: the server would refuse.
          Dom.rowActions( key.name , Keys.me.role === "viewer" ? [] : [
            Keys.expiryButton( key , function ( id , days ) { return Api.setKeyExpiry( id , days ); } ),
            Keys.signInButton( key ),
            Keys.mintButton( key ),
            Keys.revokeButton( key , function ( id ) { return Api.revokeKey( id ); } ),
            Keys.deleteButton( key , function ( id ) { return Api.deleteKey( id ); } , function ( id ) { return Api.restoreKey( id ); } ),
          ] ),
        ] } ),
      ] } ) );
    } );
  },

  async refreshAll() {
    await this.loadTargets();
    const body = Dom.get( "admin-keys-table" ).querySelector( "tbody" );
    await Pager.load( "admin-keys-table" , "keys" , ( offset ) => Api.listAllKeys( offset , Pager.params( "admin-keys-table" ) ) , function ( key ) {
      body.appendChild( Dom.el( "tr" , { children: [
        Dom.el( "td" , { text: key.display_name || ( "#" + key.user_id ) } ),
        Keys.nameCell( key , ( id , name , expect ) => Api.renameAnyKey( id , name , expect ) , () => Keys.refresh() ),
        Dom.el( "td" , { text: key.role } ),
        Keys.statusCell( key ),
        Dom.el( "td" , { children: [ Dom.when( key.last_used_at , I18n.get( "api_keys.never" ) ) ] } ),
        Dom.el( "td" , { children: [ Dom.when( key.expires_at , I18n.get( "api_keys.never" ) ) ] } ),
        Dom.el( "td" , { children: [
          Dom.rowActions( key.name , [
            Keys.mayExtend( key ) ? Keys.expiryButton( key , function ( id , days ) { return Api.setAnyKeyExpiry( id , days ); } ) : null,
            Keys.revokeButton( key , function ( id ) { return Api.revokeAnyKey( id ); } ),
            Keys.deleteButton( key , function ( id ) { return Api.deleteAnyKey( id ); } , function ( id ) { return Api.restoreAnyKey( id ); } ),
          ] ),
        ] } ),
      ] } ) );
    } );
  },
};
