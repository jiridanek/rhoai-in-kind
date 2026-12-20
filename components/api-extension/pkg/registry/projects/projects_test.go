package projects

import (
	"context"
	"testing"

	projectv1 "github.com/openshift/api/project/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func TestNamespaceToProject(t *testing.T) {
	namespace := &corev1.Namespace{
		ObjectMeta: metav1.ObjectMeta{
			Name:            "ldap-user2-dev",
			ResourceVersion: "2560601",
			Labels: map[string]string{
				"kubernetes.io/metadata.name": "ldap-user2-dev",
				"opendatahub.io/dashboard":    "true",
			},
			Annotations: map[string]string{
				"openshift.io/display-name": "LDAP User2 Dev",
				"openshift.io/requester":    "ldap-user2",
			},
		},
		Status: corev1.NamespaceStatus{Phase: corev1.NamespaceActive},
	}

	project := namespaceToProject(namespace)

	if got := project.Kind; got != "Project" {
		t.Errorf("Kind = %q, want %q", got, "Project")
	}
	if got := project.APIVersion; got != projectv1.GroupVersion.String() {
		t.Errorf("APIVersion = %q, want %q", got, projectv1.GroupVersion.String())
	}
	if project.Name != namespace.Name {
		t.Errorf("Name = %q, want %q", project.Name, namespace.Name)
	}
	if project.ResourceVersion != namespace.ResourceVersion {
		t.Errorf("ResourceVersion = %q, want %q", project.ResourceVersion, namespace.ResourceVersion)
	}
	for k, want := range namespace.Labels {
		if got := project.Labels[k]; got != want {
			t.Errorf("Labels[%q] = %q, want %q", k, got, want)
		}
	}
	for k, want := range namespace.Annotations {
		if got := project.Annotations[k]; got != want {
			t.Errorf("Annotations[%q] = %q, want %q", k, got, want)
		}
	}
	if got := project.Status.Phase; got != namespace.Status.Phase {
		t.Errorf("Status.Phase = %q, want %q", got, namespace.Status.Phase)
	}
}

func TestConvertToTableProject(t *testing.T) {
	r := &REST{}

	project := &projectv1.Project{
		ObjectMeta: metav1.ObjectMeta{Name: "ldap-user2-dev", ResourceVersion: "42"},
	}

	table, err := r.ConvertToTable(context.Background(), project, nil)
	if err != nil {
		t.Fatalf("ConvertToTable() returned error: %v", err)
	}
	checkProjectTable(t, table, 1, "ldap-user2-dev")
	if len(table.ColumnDefinitions) == 0 {
		t.Error("ColumnDefinitions unexpectedly empty without NoHeaders option")
	}
	if got := table.ListMeta.ResourceVersion; got != "42" {
		t.Errorf("table ListMeta.ResourceVersion = %q, want %q", got, "42")
	}
}

func TestConvertToTableProjectList(t *testing.T) {
	r := &REST{}

	list := &projectv1.ProjectList{
		Items: []projectv1.Project{
			{ObjectMeta: metav1.ObjectMeta{Name: "ldap-user2-dev"}},
			{ObjectMeta: metav1.ObjectMeta{Name: "admin-user-project"}},
		},
	}

	table, err := r.ConvertToTable(context.Background(), list, nil)
	if err != nil {
		t.Fatalf("ConvertToTable() returned error: %v", err)
	}
	checkProjectTable(t, table, 2, "ldap-user2-dev")
}

func TestConvertToTableNoHeaders(t *testing.T) {
	r := &REST{}

	table, err := r.ConvertToTable(context.Background(), &projectv1.Project{ObjectMeta: metav1.ObjectMeta{Name: "ldap-user2-dev"}}, &metav1.TableOptions{NoHeaders: true})
	if err != nil {
		t.Fatalf("ConvertToTable() returned error: %v", err)
	}
	if len(table.ColumnDefinitions) != 0 {
		t.Errorf("ColumnDefinitions = %d entries, want 0 with NoHeaders", len(table.ColumnDefinitions))
	}
}

// checkProjectTable verifies the common invariants of every Table produced by ConvertToTable.
func checkProjectTable(t *testing.T, table *metav1.Table, wantRowCount int, wantFirstName string) {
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
