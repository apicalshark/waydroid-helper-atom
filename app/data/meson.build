gnome.compile_resources(
  'waydroid-aio',
  '@0@.gresource.xml'.format(app_id),
  gresource_bundle: true,
  install: true,
  install_dir: pkgdatadir,
)

install_data(
  '@0@.gschema.xml'.format(app_id),
  install_dir: get_option('datadir') / 'glib-2.0' / 'schemas',
)

install_data(
  'devices.json',
  install_dir: pkgdatadir / 'data',
)

scalable_dir = 'icons' / 'hicolor' / 'scalable' / 'apps'
install_data(
  scalable_dir / '@0@.svg'.format(app_id),
  install_dir: get_option('datadir') / scalable_dir,
)

symbolic_dir = 'icons' / 'hicolor' / 'symbolic' / 'apps'
install_data(
  symbolic_dir / '@0@-symbolic.svg'.format(app_id),
  install_dir: get_option('datadir') / symbolic_dir,
)
