package plugins

import (
	"context"
	"fmt"
	"net/http"

	"github.com/mitchellh/mapstructure"
	"github.com/rs/zerolog/log"

	// Embedded plugin: CrowdSec bouncer (upstream maxlerebourg), compiled
	// natively instead of interpreted by yaegi (deadlock incidents 2026-12).
	bouncer "github.com/maxlerebourg/crowdsec-bouncer-traefik-plugin"
	bouncerconfig "github.com/maxlerebourg/crowdsec-bouncer-traefik-plugin/pkg/configuration"
)

// embeddedPluginDescriptor describes a natively-compiled plugin.
type embeddedPluginDescriptor struct {
	createConfig func() interface{}
	callNew      func(ctx context.Context, next http.Handler, config interface{}, name string) (http.Handler, error)
}

// embeddedPlugins is the internal registry of compiled-in plugins. Keys are
// the plugin names used in dynamic configuration ("plugin: <key>"): the
// generated stack config registers plugin middlewares under "crowdsec".
var embeddedPlugins = map[string]embeddedPluginDescriptor{
	"crowdsec": {
		createConfig: func() interface{} {
			// Check if bouncer has CreateConfig, otherwise use configuration.New()
			if cfg := bouncer.CreateConfig(); cfg != nil {
				return cfg
			}
			return bouncerconfig.New()
		},
		callNew: func(ctx context.Context, next http.Handler, config interface{}, name string) (http.Handler, error) {
			// Two-value form: a future plugin restructuring its config package
			// must fail the config build with a clear error, not panic the edge.
			typed, ok := config.(*bouncerconfig.Config)
			if !ok {
				return nil, fmt.Errorf("crowdsec: unexpected config type %T (plugin API changed?)", config)
			}
			return bouncer.New(ctx, next, typed, name)
		},
	},
}

// IsEmbeddedPlugin reports whether pluginName is compiled into the binary.
func IsEmbeddedPlugin(pluginName string) bool {
	_, exists := embeddedPlugins[pluginName]
	return exists
}

// BuildEmbeddedPlugin builds an embedded plugin middleware the same way yaegi
// would: create the plugin's default config, decode the dynamic configuration
// onto it, and return a constructor calling the plugin's New directly.
func BuildEmbeddedPlugin(ctx context.Context, pluginName string, config map[string]interface{}, middlewareName string) (Constructor, error) {
	descriptor, exists := embeddedPlugins[pluginName]
	if !exists {
		return nil, fmt.Errorf("unknown embedded plugin: %s", pluginName)
	}

	// INFO on purpose: the smoke gate asserts this line, so it must not
	// depend on the log level configured in the static config (a DEBUG-only
	// line is filtered when the gate runs at any other level).
	log.Info().
		Str("plugin", pluginName).
		Str("middleware", middlewareName).
		Msg("Building natively-compiled plugin (yaegi not involved)")

	cfg := descriptor.createConfig()

	if len(config) > 0 {
		decoderConfig := &mapstructure.DecoderConfig{
			DecodeHook:       mapstructure.StringToSliceHookFunc(","),
			WeaklyTypedInput: true,
			Result:           cfg,
		}

		decoder, err := mapstructure.NewDecoder(decoderConfig)
		if err != nil {
			return nil, fmt.Errorf("failed to create configuration decoder: %w", err)
		}

		if err := decoder.Decode(config); err != nil {
			return nil, fmt.Errorf("failed to decode configuration: %w", err)
		}
	}

	return func(ctx context.Context, next http.Handler) (http.Handler, error) {
		return descriptor.callNew(ctx, next, cfg, middlewareName)
	}, nil
}
