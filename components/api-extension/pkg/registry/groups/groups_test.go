package groups

import (
	"context"
	"testing"

	userv1 "github.com/openshift/api/user/v1"
	metainternalversion "k8s.io/apimachinery/pkg/apis/meta/internalversion"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
)

func TestGet(t *testing.T) {
	r := &REST{}

	// groups.REST.Get returns a synthetic Group and never touches the cluster.
	obj, err := r.Get(context.Background(), "whatever", &metav1.GetOptions{})
	if err != nil {
		t.Fatalf("Get() returned error: %v", err)
	}

	u, ok := obj.(*unstructured.Unstructured)
	if !ok {
		t.Fatalf("expected *unstructured.Unstructured, got %T", obj)
	}
	if got := u.GetAPIVersion(); got != "user.openshift.io/v1" {
		t.Errorf("apiVersion = %q, want %q", got, "user.openshift.io/v1")
	}
	if got := u.GetKind(); got != "Group" {
		t.Errorf("kind = %q, want %q", got, "Group")
	}
	if got := u.GetName(); got != "admin-user" {
		t.Errorf("metadata.name = %q, want %q", got, "admin-user")
	}
}

func TestList(t *testing.T) {
	r := &REST{}

	obj, err := r.List(context.Background(), &metainternalversion.ListOptions{})
	if err != nil {
		t.Fatalf("List() returned error: %v", err)
	}

	list, ok := obj.(*userv1.GroupList)
	if !ok {
		t.Fatalf("expected *userv1.GroupList, got %T", obj)
	}
	if len(list.Items) != 0 {
		t.Errorf("List() returned %d items, want an empty list", len(list.Items))
	}
}

func TestConvertToTableGroup(t *testing.T) {
	r := &REST{}

	group := &userv1.Group{ObjectMeta: metav1.ObjectMeta{Name: "admin-user"}}

	for name, obj := range map[string]runtime.Object{
		"typed":        group,
		"unstructured": unstructuredFromGroup(t, group),
	} {
		t.Run(name, func(t *testing.T) {
			table, err := r.ConvertToTable(context.Background(), obj, nil)
			if err != nil {
				t.Fatalf("ConvertToTable() returned error: %v", err)
			}
			checkGroupTable(t, table, 1, "admin-user")
			if len(table.ColumnDefinitions) == 0 {
				t.Error("ColumnDefinitions unexpectedly empty without NoHeaders option")
			}
		})
	}
}

func TestConvertToTableGroupList(t *testing.T) {
	r := &REST{}

	list := &userv1.GroupList{
		Items: []userv1.Group{
			{ObjectMeta: metav1.ObjectMeta{Name: "dedicated-admins"}},
			{ObjectMeta: metav1.ObjectMeta{Name: "cluster-admins"}},
		},
	}

	table, err := r.ConvertToTable(context.Background(), list, nil)
	if err != nil {
		t.Fatalf("ConvertToTable() returned error: %v", err)
	}
	checkGroupTable(t, table, 2, "dedicated-admins")
}

func TestConvertToTableNoHeaders(t *testing.T) {
	r := &REST{}

	table, err := r.ConvertToTable(context.Background(), &userv1.Group{ObjectMeta: metav1.ObjectMeta{Name: "admin-user"}}, &metav1.TableOptions{NoHeaders: true})
	if err != nil {
		t.Fatalf("ConvertToTable() returned error: %v", err)
	}
	if len(table.ColumnDefinitions) != 0 {
		t.Errorf("ColumnDefinitions = %d entries, want 0 with NoHeaders", len(table.ColumnDefinitions))
	}
}

// checkGroupTable verifies the common invariants of every Table produced by ConvertToTable.
func checkGroupTable(t *testing.T, table *metav1.Table, wantRowCount int, wantFirstName string) {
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

// unstructuredFromGroup converts a Group to the unstructured form REST.Get returns.
func unstructuredFromGroup(t *testing.T, group *userv1.Group) *unstructured.Unstructured {
	t.Helper()

	group = group.DeepCopy()
	group.TypeMeta = metav1.TypeMeta{Kind: "Group", APIVersion: "user.openshift.io/v1"}
	content, err := runtime.DefaultUnstructuredConverter.ToUnstructured(group)
	if err != nil {
		t.Fatalf("ToUnstructured() returned error: %v", err)
	}
	return &unstructured.Unstructured{Object: content}
}
