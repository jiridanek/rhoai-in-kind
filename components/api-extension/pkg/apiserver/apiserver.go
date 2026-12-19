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

package apiserver

import (
	appsv1 "api-extension/pkg/apis/user/v1"
	appsregistry "api-extension/pkg/registry"
	"api-extension/pkg/registry/groups"
	projectrequeststorage "api-extension/pkg/registry/projectrequests"
	projectstorage "api-extension/pkg/registry/projects"
	applicationstorage "api-extension/pkg/registry/users"
	projectv1 "github.com/openshift/api/project/v1"
	userv1 "github.com/openshift/api/user/v1"

	//"fmt"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/runtime/serializer"
	"k8s.io/apiserver/pkg/registry/rest"
	genericapiserver "k8s.io/apiserver/pkg/server"
	//"k8s.io/client-go/dynamic"
	restclient "k8s.io/client-go/rest"
)

var (
	// Scheme defines methods for serializing and deserializing API objects.
	Scheme = runtime.NewScheme()
	// Codecs provides methods for retrieving codecs and serializers for specific
	// versions and content types.
	Codecs              = serializer.NewCodecFactory(Scheme)
	WardleComponentName = "wardle"
)

func init() {
	// TODO: this just duplicated the openshift def
	//install.Install(Scheme)

	// we need to add the options to empty v1
	// TODO fix the server code to avoid this
	metav1.AddToGroupVersion(Scheme, schema.GroupVersion{Version: "v1"})

	// TODO: keep the generic API server from wanting this
	unversioned := schema.GroupVersion{Group: "", Version: "v1"}
	Scheme.AddUnversionedTypes(unversioned,
		&metav1.Status{},
		&metav1.APIVersions{},
		&metav1.APIGroupList{},
		&metav1.APIGroup{},
		&metav1.APIResourceList{},
	)

	if projectv1.Install(Scheme) != nil {
		panic("unable to register projects with Openshift API server")
	}
	if userv1.Install(Scheme) != nil {
		panic("unable to register projects with Openshift API server")
	}
	//utilruntime.Must(openshiftscheme.AddToScheme(Scheme))
	//utilruntime.Must(generated_openapi.AddToScheme(Scheme))

}

// ExtraConfig holds custom apiserver config
type ExtraConfig struct {
	ClientConfig *restclient.Config
}

// Config defines the config for the apiserver
type Config struct {
	GenericConfig *genericapiserver.RecommendedConfig
	ExtraConfig   ExtraConfig
}

// WardleServer contains state for a Kubernetes cluster master/api server.
type WardleServer struct {
	GenericAPIServer *genericapiserver.GenericAPIServer
}

type completedConfig struct {
	GenericConfig genericapiserver.CompletedConfig
	ExtraConfig   *ExtraConfig
}

// CompletedConfig embeds a private pointer that cannot be instantiated outside of this package.
type CompletedConfig struct {
	*completedConfig
}

// Complete fills in any fields not set that are required to have valid data. It's mutating the receiver.
func (cfg *Config) Complete() CompletedConfig {
	c := completedConfig{
		cfg.GenericConfig.Complete(),
		&cfg.ExtraConfig,
	}

	return CompletedConfig{&c}
}

// New returns a new instance of WardleServer from the given config.
func (c completedConfig) New() (*WardleServer, error) {
	genericServer, err := c.GenericConfig.New("sample-apiserver", genericapiserver.NewEmptyDelegate())
	if err != nil {
		return nil, err
	}

	s := &WardleServer{
		GenericAPIServer: genericServer,
	}

	apiGroupInfo := genericapiserver.NewDefaultAPIGroupInfo(appsv1.GroupName, Scheme, metav1.ParameterCodec, Codecs)
	projectApiGroupInfo := genericapiserver.NewDefaultAPIGroupInfo(projectv1.GroupName, Scheme, metav1.ParameterCodec, Codecs)

	apiGroupInfo.PrioritizedVersions = []schema.GroupVersion{userv1.SchemeGroupVersion}
	projectApiGroupInfo.PrioritizedVersions = []schema.GroupVersion{projectv1.SchemeGroupVersion}

	// https://github.com/cozystack/cozystack/blob/8267072da24a8220f9e5d8551695b00d6bd576b6/pkg/apiserver/apiserver.go#L114
	// Create a dynamic client for HelmRelease using InClusterConfig.
	//inClusterConfig, err := restclient.InClusterConfig()
	//if err != nil {
	//	return nil, fmt.Errorf("unable to get in-cluster config: %v", err)
	//}
	//
	//dynamicClient, err := dynamic.NewForConfig(inClusterConfig)
	//if err != nil {
	//	return nil, fmt.Errorf("unable to create dynamic client: %v", err)
	//}

	v1storage := map[string]rest.Storage{}
	projectv1storage := map[string]rest.Storage{}

	// this is where the custom logic is plugged into the generic apiserver
	// who controls the storage, controls the past
	// sho controls the past, shapes the present
	// who shapes the present, holds the keys to the future
	storage := applicationstorage.NewREST(c.ExtraConfig.ClientConfig)
	v1storage["users"] = appsregistry.RESTInPeace(storage)
	groupstorage := groups.NewREST(c.ExtraConfig.ClientConfig)
	v1storage["groups"] = groupstorage

	projectv1storage["projects"] = projectstorage.NewREST(c.ExtraConfig.ClientConfig)
	projectv1storage["projectrequests"] = projectrequeststorage.NewREST(c.ExtraConfig.ClientConfig)

	apiGroupInfo.VersionedResourcesStorageMap["v1"] = v1storage
	projectApiGroupInfo.VersionedResourcesStorageMap["v1"] = projectv1storage

	if err := s.GenericAPIServer.InstallAPIGroup(&apiGroupInfo); err != nil {
		return nil, err
	}
	if err := s.GenericAPIServer.InstallAPIGroup(&projectApiGroupInfo); err != nil {
		return nil, err
	}

	return s, nil
}
