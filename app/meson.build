project('waydroid-aio',
  version: '0.1.0',
  meson_version: '>= 0.62.0',
  default_options: ['warning_level=2', 'werror=false'],
)

gnome = import('gnome')
i18n = import('i18n')
python = import('python')

app_id = 'io.github.waydroid_aio.Desktop'
pkgdatadir = get_option('prefix') / get_option('datadir') / meson.project_name()
libdir = get_option('prefix') / get_option('libdir')

embedded = get_option('embedded_window').require(
  meson.version().version_compare('>=1.8'),
  error_message: 'Casilda requires Meson 1.8 or later',
)
has_embedded_window = false
if (dependency('gtk4', version: '>=4.24', required: embedded).found() and
    dependency('wlroots-0.20', required: embedded).found())
  has_embedded_window = subproject('casilda', required: embedded).found()
endif

gamepad = get_option('gamepad').require(
  has_embedded_window,
  error_message: 'Gamepad input requires the embedded window',
)
has_gamepad = false
if has_embedded_window
  has_gamepad = subproject('libmanette', required: gamepad, default_options: [
    'demos=false', 'build-tests=false', 'vapi=false', 'introspection=true', 'gudev=enabled',
  ]).found()
endif

summary({'Embedded window': has_embedded_window, 'Gamepad': has_gamepad}, bool_yn: true)

conf = configuration_data()
conf.set('APP_ID', app_id)
conf.set('VERSION', meson.project_version())
conf.set('EMBEDDED_WINDOW', has_embedded_window ? 'True' : 'False')
conf.set('GAMEPAD', has_gamepad ? 'True' : 'False')
conf.set('prefix', get_option('prefix'))
conf.set('localedir', get_option('prefix') / get_option('localedir'))
conf.set('pkgdatadir', pkgdatadir)
conf.set('libdir', libdir)
conf.set('datadir', get_option('prefix') / get_option('datadir'))
conf.set('bindir', get_option('prefix') / get_option('bindir'))
conf.set('project_name', meson.project_name())
conf.set('PYTHON', python.find_installation('python3').full_path())
conf.set('build_appimage', get_option('build_appimage') ? 'True' : 'False')

configure_file(
  input: 'waydroid_aio/build_features.py.in',
  output: 'build_features.py',
  configuration: conf,
  install: true,
  install_dir: pkgdatadir / 'waydroid_aio',
)

configure_file(
  input: 'waydroid_aio/waydroid-aio.in',
  output: 'waydroid-aio',
  configuration: conf,
  install: true,
  install_dir: get_option('bindir'),
  install_mode: 'rwxr-xr-x',
)

install_subdir(
  'waydroid_aio',
  install_dir: pkgdatadir,
  exclude_files: ['build_features.py', 'build_features.py.in', 'waydroid-aio.in'],
  exclude_directories: ['__pycache__'],
)

subdir('data')
subdir('po')

gnome.post_install(
  glib_compile_schemas: true,
  gtk_update_icon_cache: true,
)
