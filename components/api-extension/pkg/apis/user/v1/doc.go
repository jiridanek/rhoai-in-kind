/*
Copyright 2018 The Kubernetes Authors.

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

// +k8s:openapi-gen=true
// +k8s:deepcopy-gen=package
// +k8s:conversion-gen=k8s.io/sample-apiserver/pkg/apis/wardle
// +k8s:defaulter-gen=TypeMeta
// +groupName=wardle.example.com

// Package v1 is the v1 version of the API.
package v1

/**
$ oc get --raw '/apis/user.openshift.io/v1/users/~'
{
	"kind":"User",
	"apiVersion":"user.openshift.io/v1",
	"metadata":{
		"name":"htpasswd-cluster-admin-user",
		"uid":"762e9fc7-714a-4194-8d43-89c04073baf3",
		"resourceVersion":"9959783",
		"creationTimestamp":"2024-10-16T08:46:54Z"
	},
	"identities":["htpasswd-cluster-admin:htpasswd-cluster-admin-user"],
	"groups":["dedicated-admins","system:authenticated","system:authenticated:oauth"]
}
*/
