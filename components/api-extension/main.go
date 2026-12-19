/*
Copyright 2016 The Kubernetes Authors.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

// https://github.com/kubernetes/sample-apiserver/blob/master/pkg/cmd/server/start.go

package main

import (
	v1 "api-extension/pkg/apis/user/v1"
	sampleopenapi "api-extension/pkg/generated/openapi"
	"context"
	"fmt"
	"github.com/spf13/cobra"
	"io"
	"k8s.io/apimachinery/pkg/util/version"
	"k8s.io/apiserver/pkg/endpoints/openapi"
	utilfeature "k8s.io/apiserver/pkg/util/feature"
	utilversion "k8s.io/component-base/version"
	"k8s.io/kube-openapi/pkg/common"
	"maps"

	//"k8s.io/apimachinery/pkg/runtime/schema"
	projectopenapi "github.com/openshift/api/openapi/generated_openapi"
	//useropenapi "github.com/openshift/api/openapi/generated_openapi"
	utilruntime "k8s.io/apimachinery/pkg/util/runtime"
	netutils "k8s.io/utils/net"
	"net"

	"api-extension/pkg/apiserver"
	//"k8s.io/apimachinery/pkg/runtime"
	utilerrors "k8s.io/apimachinery/pkg/util/errors"
	genericoptions "k8s.io/apiserver/pkg/server/options"
	"k8s.io/component-base/featuregate"
	"os"

	genericapiserver "k8s.io/apiserver/pkg/server"
	"k8s.io/component-base/cli"
)

const defaultEtcdPathPrefix = "/registry/wardle.example.com"

func main() {
	ctx := genericapiserver.SetupSignalContext()
	options := NewWardleServerOptions(os.Stdout, os.Stderr)
	cmd := NewCommandStartWardleServer(ctx, options, false)
	code := cli.Run(cmd)
	os.Exit(code)
}

// WardleServerOptions contains state for master/api server
type WardleServerOptions struct {
	RecommendedOptions *genericoptions.RecommendedOptions

	StdOut io.Writer
	StdErr io.Writer

	AlternateDNS []string
}

// Validate validates WardleServerOptions
func (o WardleServerOptions) Validate(args []string) error {
	errors := []error{}
	errors = append(errors, o.RecommendedOptions.Validate()...)
	errors = append(errors, featuregate.DefaultComponentGlobalsRegistry.Validate()...)
	return utilerrors.NewAggregate(errors)
}

// Complete fills in fields required to have valid data
func (o *WardleServerOptions) Complete() error {
	return nil
}

// Config returns config for the api server given WardleServerOptions
func (o *WardleServerOptions) Config() (*apiserver.Config, error) {
	// TODO have a "real" external address
	if err := o.RecommendedOptions.SecureServing.MaybeDefaultWithSelfSignedCerts("localhost", o.AlternateDNS, []net.IP{netutils.ParseIPSloppy("127.0.0.1")}); err != nil {
		return nil, fmt.Errorf("error creating self-signed certificates: %v", err)
	}

	serverConfig := genericapiserver.NewRecommendedConfig(apiserver.Codecs)

	GetOpenAPIDefinitions := func(ref common.ReferenceCallback) map[string]common.OpenAPIDefinition {
		//import "k8s.io/apimachinery/pkg/version"
		//m := map[string]common.OpenAPIDefinition{
		//	"k8s.io/apimachinery/pkg/version.Info": version.OpenAPIDefinition(),
		//	// Add other definitions as needed
		//}
		//_ = m

		a := sampleopenapi.GetOpenAPIDefinitions(ref)
		//a := useropenapi.GetOpenAPIDefinitions(ref)
		b := projectopenapi.GetOpenAPIDefinitions(ref)

		maps.Copy(a, b)
		return a

		//return b
	}

	serverConfig.OpenAPIConfig = genericapiserver.DefaultOpenAPIConfig(GetOpenAPIDefinitions, openapi.NewDefinitionNamer(apiserver.Scheme))
	serverConfig.OpenAPIConfig.Info.Title = "Wardle"
	serverConfig.OpenAPIConfig.Info.Version = "0.1"

	serverConfig.OpenAPIV3Config = genericapiserver.DefaultOpenAPIV3Config(GetOpenAPIDefinitions, openapi.NewDefinitionNamer(apiserver.Scheme))
	serverConfig.OpenAPIV3Config.Info.Title = "Wardle"
	serverConfig.OpenAPIV3Config.Info.Version = "0.1"

	serverConfig.FeatureGate = featuregate.DefaultComponentGlobalsRegistry.FeatureGateFor(featuregate.DefaultKubeComponent)
	serverConfig.EffectiveVersion = featuregate.DefaultComponentGlobalsRegistry.EffectiveVersionFor(apiserver.WardleComponentName)

	if err := o.RecommendedOptions.ApplyTo(serverConfig); err != nil {
		return nil, err
	}

	config := &apiserver.Config{
		GenericConfig: serverConfig,
		ExtraConfig: apiserver.ExtraConfig{
			// take the upstream API server config from the serverConfig
			// this is more reliable than using the inclusterconfig, as we may not run in cluster
			// c.f. // https://github.com/cozystack/cozystack/blob/8267072da24a8220f9e5d8551695b00d6bd576b6/pkg/apiserver/apiserver.go#L114
			ClientConfig: serverConfig.ClientConfig,
		},
	}
	return config, nil
}

// RunWardleServer starts a new WardleServer given WardleServerOptions
func (o WardleServerOptions) RunWardleServer(ctx context.Context) error {
	config, err := o.Config()
	if err != nil {
		return err
	}

	server, err := config.Complete().New()
	if err != nil {
		return err
	}

	server.GenericAPIServer.AddPostStartHookOrDie("start-sample-server-informers", func(context genericapiserver.PostStartHookContext) error {
		return nil
	})

	return server.GenericAPIServer.PrepareRun().RunWithContext(ctx)
}

// NewWardleServerOptions returns a new WardleServerOptions
func NewWardleServerOptions(out, errOut io.Writer) *WardleServerOptions {
	o := &WardleServerOptions{
		RecommendedOptions: genericoptions.NewRecommendedOptions(
			"",
			apiserver.Codecs.LegacyCodec(v1.SchemeGroupVersion),
		),

		StdOut: out,
		StdErr: errOut,
	}
	// https://kubernetes.io/blog/2024/11/21/dynamic-kubernetes-api-server-for-cozystack/#disable-etcd-support
	o.RecommendedOptions.Etcd = nil
	return o
}

// NewCommandStartWardleServer provides a CLI handler for 'start master' command
// with a default WardleServerOptions.
func NewCommandStartWardleServer(ctx context.Context, defaults *WardleServerOptions, skipDefaultComponentGlobalsRegistrySet bool) *cobra.Command {
	o := *defaults
	cmd := &cobra.Command{
		Short: "Launch a fake OpenShift compatibility API server",
		Long:  "Launch a fake OpenShift compatibility API server",
		PersistentPreRunE: func(*cobra.Command, []string) error {
			if skipDefaultComponentGlobalsRegistrySet {
				return nil
			}
			return featuregate.DefaultComponentGlobalsRegistry.Set()
		},
		RunE: func(c *cobra.Command, args []string) error {
			if err := o.Complete(); err != nil {
				return err
			}
			if err := o.Validate(args); err != nil {
				return err
			}
			if err := o.RunWardleServer(c.Context()); err != nil {
				return err
			}
			return nil
		},
	}
	cmd.SetContext(ctx)

	flags := cmd.Flags()
	o.RecommendedOptions.AddFlags(flags)

	// Create a default version object for the "Apps" component.
	defaultWardleVersion := "1.1"
	// Register the "Apps" component in the global component registry,
	// associating it with its effective version and feature gate configuration.
	_, appsFeatureGate := featuregate.DefaultComponentGlobalsRegistry.ComponentGlobalsOrRegister(
		apiserver.WardleComponentName, utilversion.DefaultBuildEffectiveVersion(),
		featuregate.NewVersionedFeatureGate(version.MustParse(defaultWardleVersion)))

	// Add feature gate specifications for the "Apps" component.
	utilruntime.Must(appsFeatureGate.AddVersioned(map[featuregate.Feature]featuregate.VersionedSpecs{}))

	// Register the default kube component if not already present in the global registry.
	_, _ = featuregate.DefaultComponentGlobalsRegistry.ComponentGlobalsOrRegister(
		featuregate.DefaultKubeComponent,
		utilversion.DefaultBuildEffectiveVersion(),
		utilfeature.DefaultMutableFeatureGate)

	// Add flags from the global component registry.
	featuregate.DefaultComponentGlobalsRegistry.AddFlags(flags)

	return cmd
}

//package main
//
//import (
//	"context"
//	"crypto/tls"
//	"fmt"
//	"net/http"
//	"os"
//)
//
//import (
//	"os"
//
//	genericapiserver "k8s.io/apiserver/pkg/server"
//	"k8s.io/component-base/cli"
//	"k8s.io/sample-apiserver/pkg/cmd/server"
//)
//
//import (
//	"context"
//	"crypto/tls"
//	"fmt"
//	"net/http"
//
//	//"net/http"
//
//	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
//	"k8s.io/apimachinery/pkg/runtime"
//	//"k8s.io/apimachinery/pkg/runtime/schema"
//	"k8s.io/apiserver/pkg/registry/rest"
//	genericapiserver "k8s.io/apiserver/pkg/server"
//	"k8s.io/apiserver/pkg/server/options"
//)
//
//import (
//	"crypto/tls"
//	"fmt"
//	"net/http"
//
//	"github.com/emicklei/go-restful/v3"
//	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
//	"kubevirt.io/client-go/kubecli"
//	"kubevirt.io/client-go/log"
//
//	api "kubevirt.io/vm-console-proxy/api/v1"
//	"kubevirt.io/vm-console-proxy/pkg/console/authConfig"
//	"kubevirt.io/vm-console-proxy/pkg/console/service"
//	"kubevirt.io/vm-console-proxy/pkg/console/tlsconfig"
//	"kubevirt.io/vm-console-proxy/pkg/filewatch"
//)
//
//func main() {
//	ctx := genericapiserver.SetupSignalContext()
//	options := server.NewWardleServerOptions(os.Stdout, os.Stderr)
//	cmd := server.NewCommandStartWardleServer(ctx, options, false)
//	code := cli.Run(cmd)
//	os.Exit(code)
//}
//
//// Define your User type
//type User struct {
//	metav1.TypeMeta   `json:",inline"`
//	metav1.ObjectMeta `json:"metadata,omitempty"`
//
//	Spec   UserSpec   `json:"spec,omitempty"`
//	Status UserStatus `json:"status,omitempty"`
//}
//
//type UserSpec struct {
//	// Define user properties
//}
//
//type UserStatus struct {
//	// Define status fields
//}
//
//// Implement the necessary interfaces for your User type
//
//// UserStorage implements rest.Storage for User
//type UserStorage struct{}
//
//func (s *UserStorage) New() runtime.Object {
//	return &User{}
//}
//
//func (s *UserStorage) Get(ctx context.Context, name string, options *metav1.GetOptions) (runtime.Object, error) {
//	if name == "~" {
//		// Here you would implement the logic to get the current user
//		// For this example, we're just returning a placeholder
//		return &User{
//			ObjectMeta: metav1.ObjectMeta{Name: "current-user"},
//			Spec:       UserSpec{ /* fill in user details */ },
//		}, nil
//	}
//	// Implement logic for getting other users
//	return nil, fmt.Errorf("user not found")
//}
//
//// Implement other necessary methods for rest.Storage
//
//func main2() {
//	// Set up the API server options
//	serverOptions := options.NewServerRunOptions()
//	// Configure your options here
//
//	// Create the server
//	server, err := serverOptions.ToServerConfig()
//	if err != nil {
//		// Handle error
//	}
//
//	// Set up your API group
//	userGroup := genericapiserver.NewDefaultAPIGroupInfo("user.openshift.io", runtime.NewScheme())
//	userStorage := &UserStorage{}
//	userGroup.VersionedResourcesStorageMap["v1"] = map[string]rest.Storage{
//		"users": userStorage,
//	}
//
//	// Install API group
//	if err := server.InstallAPIGroup(&userGroup); err != nil {
//		// Handle error
//	}
//
//	// Start the server
//	if err := server.GenericAPIServer.PrepareRun().Run(wait.NeverStop); err != nil {
//		// Handle error
//	}
//}
//
//const (
//	defaultAddress = "0.0.0.0"
//	defaultPort    = 8768
//
//	serviceCertDir = "/tmp/vm-console-proxy-cert"
//	certName       = "tls.crt"
//	keyName        = "tls.key"
//
//	configDir      = "/config"
//	TlsProfileFile = "tls-profile-v1.yaml"
//)
//
//func Run() error {
//	cli, err := kubecli.GetKubevirtClient()
//	if err != nil {
//		return err
//	}
//
//	authConfigReader, err := authConfig.CreateReader(cli.CoreV1().RESTClient())
//	if err != nil {
//		return err
//	}
//	defer authConfigReader.Stop()
//
//	watch := filewatch.New()
//
//	tlsConfigWatch := tlsconfig.NewWatch(
//		configDir, TlsProfileFile,
//		serviceCertDir, certName, keyName,
//		authConfigReader,
//	)
//	tlsConfigWatch.Reload()
//
//	if err := tlsConfigWatch.AddToFilewatch(watch); err != nil {
//		return err
//	}
//
//	watchDone := make(chan struct{})
//	defer close(watchDone)
//	go func() {
//		if err := watch.Run(watchDone); err != nil {
//			log.Log.Errorf("Error running file watch: %s", err)
//		}
//	}()
//
//	handlers := service.NewService(cli, authConfigReader)
//
//	restful.Add(webService(handlers))
//	restful.Filter(restful.OPTIONSFilter())
//
//	server := &http.Server{
//		Addr: fmt.Sprintf("%s:%d", defaultAddress, defaultPort),
//		TLSConfig: &tls.Config{
//			GetConfigForClient: func(_ *tls.ClientHelloInfo) (*tls.Config, error) {
//				return tlsConfigWatch.GetConfig()
//			},
//			GetCertificate: func(_ *tls.ClientHelloInfo) (*tls.Certificate, error) {
//				// This function is not called, but it needs to be non-nil, otherwise
//				// the server tries to load certificate from filenames passed to
//				// ListenAndServe().
//				panic("function should not be called")
//			},
//		},
//	}
//
//	return server.ListenAndServeTLS("", "")
//}
