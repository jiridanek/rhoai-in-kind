package users

import (
	"context"
	"strings"
	"testing"

	userv1 "github.com/openshift/api/user/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apiserver/pkg/authentication/user"
	"k8s.io/apiserver/pkg/endpoints/request"
)

// userContext returns a context carrying the given authenticated user, the same
// way the apiserver request authentication middleware does.
func userContext(name string) context.Context {
	return request.WithUser(context.Background(), &user.DefaultInfo{Name: name})
}

// toUnstructuredUser casts the object returned by REST.Get to its concrete type.
func toUnstructuredUser(t *testing.T, obj interface{}) *unstructured.Unstructured {
	t.Helper()
	u, ok := obj.(*unstructured.Unstructured)
	if !ok {
		t.Fatalf("expected *unstructured.Unstructured, got %T", obj)
	}
	return u
}

func TestGetServiceAccountUser(t *testing.T) {
	r := &REST{}

	// users.REST.Get derives the User from the requesting user in the context,
	// so no live cluster/client is needed.
	obj, err := r.Get(userContext("system:serviceaccount:oauth-server:ldap-user2"), "ldap-user2", &metav1.GetOptions{})
	if err != nil {
		t.Fatalf("Get() returned error: %v", err)
	}

	u := toUnstructuredUser(t, obj)

	if got := u.GetAPIVersion(); got != "user.openshift.io/v1" {
		t.Errorf("apiVersion = %q, want %q", got, "user.openshift.io/v1")
	}
	if got := u.GetKind(); got != "User" {
		t.Errorf("kind = %q, want %q", got, "User")
	}
	// The serviceaccount prefix is stripped: only the last ':'-separated segment remains.
	if got := u.GetName(); got != "ldap-user2" {
		t.Errorf("metadata.name = %q, want %q", got, "ldap-user2")
	}

	identities, ok := u.Object["identities"].([]interface{})
	if !ok || len(identities) == 0 {
		t.Errorf("identities = %#v, want a non-empty slice", u.Object["identities"])
	}
	groups, ok := u.Object["groups"].([]interface{})
	if !ok || len(groups) == 0 {
		t.Errorf("groups = %#v, want a non-empty slice", u.Object["groups"])
	}
}

func TestGetPlainUser(t *testing.T) {
	r := &REST{}

	obj, err := r.Get(userContext("admin-user"), "admin-user", &metav1.GetOptions{})
	if err != nil {
		t.Fatalf("Get() returned error: %v", err)
	}

	u := toUnstructuredUser(t, obj)
	if got := u.GetName(); got != "admin-user" {
		t.Errorf("metadata.name = %q, want %q", got, "admin-user")
	}
}

func TestGetWithoutUserInContext(t *testing.T) {
	r := &REST{}

	_, err := r.Get(context.Background(), "admin-user", &metav1.GetOptions{})
	if err == nil {
		t.Fatal("Get() without user in context: expected error, got nil")
	}
	if !strings.Contains(err.Error(), "user information not found in context") {
		t.Errorf("Get() error = %q, want it to mention missing user information", err)
	}
}

// checkTable verifies the common invariants of every Table produced by ConvertToTable.
func checkTable(t *testing.T, table *metav1.Table, wantRowCount int, wantFirstName string) {
	t.Helper()

	if got := table.APIVersion; got != "meta.k8s.io/v1" {
		t.Errorf("table apiVersion = %q, want %q", got, "meta.k8s.io/v1")
	}
	if got := table.Kind; got != "Table" {
		t.Errorf("table kind = %q, want %q", got, "Table")
	}
	if len(table.Rows) != wantRowCount {
		t.Fatalf("table has %d rows, want %d", len(table.Rows), wantRowCount)
	}
	if wantRowCount == 0 {
		return
	}
	cells := table.Rows[0].Cells
	if len(cells) != 4 {
		t.Fatalf("first row has %d cells, want 4", len(cells))
	}
	if got := cells[0]; got != wantFirstName {
		t.Errorf("first row name cell = %v, want %q", got, wantFirstName)
	}
	if got := cells[1]; got != "Unknown" {
		t.Errorf("first row ready cell = %v, want %q", got, "Unknown")
	}
	if got := cells[3]; got != "v1" {
		t.Errorf("first row version cell = %v, want %q", got, "v1")
	}
}

func TestConvertToTableUnstructuredUser(t *testing.T) {
	r := &REST{}

	obj, err := r.Get(userContext("system:serviceaccount:oauth-server:ldap-user2"), "ldap-user2", &metav1.GetOptions{})
	if err != nil {
		t.Fatalf("Get() returned error: %v", err)
	}

	table, err := r.ConvertToTable(context.Background(), obj, nil)
	if err != nil {
		t.Fatalf("ConvertToTable() returned error: %v", err)
	}
	checkTable(t, table, 1, "ldap-user2")
	if len(table.ColumnDefinitions) == 0 {
		t.Error("ColumnDefinitions unexpectedly empty without NoHeaders option")
	}
}

func TestConvertToTableTypedUser(t *testing.T) {
	r := &REST{}

	table, err := r.ConvertToTable(context.Background(), &userv1.User{ObjectMeta: metav1.ObjectMeta{Name: "admin-user"}}, nil)
	if err != nil {
		t.Fatalf("ConvertToTable() returned error: %v", err)
	}
	checkTable(t, table, 1, "admin-user")
}

func TestConvertToTableUserList(t *testing.T) {
	r := &REST{}

	list := &userv1.UserList{
		Items: []userv1.User{
			{ObjectMeta: metav1.ObjectMeta{Name: "ldap-user2"}},
			{ObjectMeta: metav1.ObjectMeta{Name: "admin-user"}},
		},
	}

	table, err := r.ConvertToTable(context.Background(), list, nil)
	if err != nil {
		t.Fatalf("ConvertToTable() returned error: %v", err)
	}
	checkTable(t, table, 2, "ldap-user2")
}

func TestConvertToTableNoHeaders(t *testing.T) {
	r := &REST{}

	for name, obj := range map[string]runtime.Object{
		"user":         &userv1.User{ObjectMeta: metav1.ObjectMeta{Name: "admin-user"}},
		"unstructured": toUnstructuredUser(t, mustGetUser(t, r)),
	} {
		t.Run(name, func(t *testing.T) {
			table, err := r.ConvertToTable(context.Background(), obj, &metav1.TableOptions{NoHeaders: true})
			if err != nil {
				t.Fatalf("ConvertToTable() returned error: %v", err)
			}
			if len(table.ColumnDefinitions) != 0 {
				t.Errorf("ColumnDefinitions = %d entries, want 0 with NoHeaders", len(table.ColumnDefinitions))
			}
		})
	}
}

func mustGetUser(t *testing.T, r *REST) runtime.Object {
	t.Helper()
	obj, err := r.Get(userContext("admin-user"), "admin-user", &metav1.GetOptions{})
	if err != nil {
		t.Fatalf("Get() returned error: %v", err)
	}
	return obj
}
