package projectrequests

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
			Name:            "test-project-request",
			ResourceVersion: "1234",
			Labels: map[string]string{
				"kubernetes.io/metadata.name": "test-project-request",
			},
			Annotations: map[string]string{
				"openshift.io/display-name": "Test Project Request",
				"openshift.io/requester":    "ldap-user2",
			},
		},
		Status: corev1.NamespaceStatus{Phase: corev1.NamespaceActive},
	}

	project := namespaceToProject(namespace)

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

func TestConvertToTableProjectRequest(t *testing.T) {
	r := &REST{}

	projectRequest := &projectv1.ProjectRequest{
		ObjectMeta: metav1.ObjectMeta{Name: "test-project-request", ResourceVersion: "42"},
	}

	table, err := r.ConvertToTable(context.Background(), projectRequest, nil)
	if err != nil {
		t.Fatalf("ConvertToTable() returned error: %v", err)
	}

	if got := table.APIVersion; got != "meta.k8s.io/v1" {
		t.Errorf("table apiVersion = %q, want %q", got, "meta.k8s.io/v1")
	}
	if got := table.Kind; got != "Table" {
		t.Errorf("table kind = %q, want %q", got, "Table")
	}
	if len(table.Rows) != 1 {
		t.Fatalf("table has %d rows, want 1", len(table.Rows))
	}
	cells := table.Rows[0].Cells
	if len(cells) != 4 {
		t.Fatalf("first row has %d cells, want 4", len(cells))
	}
	if got := cells[0]; got != "test-project-request" {
		t.Errorf("first row name cell = %v, want %q", got, "test-project-request")
	}
	if got := cells[3]; got != "v1" {
		t.Errorf("first row version cell = %v, want %q", got, "v1")
	}
	if len(table.ColumnDefinitions) == 0 {
		t.Error("ColumnDefinitions unexpectedly empty without NoHeaders option")
	}
	if got := table.ListMeta.ResourceVersion; got != "42" {
		t.Errorf("table ListMeta.ResourceVersion = %q, want %q", got, "42")
	}
}

func TestConvertToTableNoHeaders(t *testing.T) {
	r := &REST{}

	table, err := r.ConvertToTable(context.Background(), &projectv1.ProjectRequest{ObjectMeta: metav1.ObjectMeta{Name: "test-project-request"}}, &metav1.TableOptions{NoHeaders: true})
	if err != nil {
		t.Fatalf("ConvertToTable() returned error: %v", err)
	}
	if len(table.ColumnDefinitions) != 0 {
		t.Errorf("ColumnDefinitions = %d entries, want 0 with NoHeaders", len(table.ColumnDefinitions))
	}
}
