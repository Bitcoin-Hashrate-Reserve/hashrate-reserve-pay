ARCHES := x86
# When make itself lives in a folder with a space in its name (Xcode on an external drive, for example),
# the SDK's build steps cannot call it by its full path. Calling it by name avoids that.
MAKE := make
# overrides to s9pk.mk must precede the include statement
include node_modules/@start9labs/start-sdk/s9pk.mk
